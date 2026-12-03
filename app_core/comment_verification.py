"""Complete comment verification, retaining comment identities and child replies."""
import json
import logging
logger = logging.getLogger(__name__)
import aiohttp
from app_core.account_limits import async_request, observe
from app_core import instagram_api as api
from app_core.validators import is_valid_username


async def fetch_complete_comments(media_id, token_record, session, orders=('recent', 'popular')):
    records = {}
    parents = {}
    complete = True
    failure_status = 200
    order_ids = {}
    exhausted_orders = set()
    reported_totals = set()
    totals_valid = True
    active_ids = None
    username = api._get_username(token_record)
    async def fetch(path, params, *, graphql=False):
        token = api.current_token(username, token_record.get('token', ''))
        headers = api.build_auth_headers(token, token_record.get('user_agent', ''), token_record.get('android_id_yeni', ''), token_record.get('device_id', ''), username=username)
        headers['Accept-Encoding'] = 'gzip, deflate'
        url = ('https://www.instagram.com/graphql/query/' if graphql else
               'https://i.instagram.com/api/v1/media/'+str(media_id)+'/'+path)
        headers, revision = api.prepare_async_headers(username, url, headers)
        async with async_request(session.get, username, url, params=params, headers=headers, proxy=api.get_outbound_proxy(), timeout=aiohttp.ClientTimeout(total=10)) as response:
            from app_core.session_state import update_session, response_cookies
            update_session(username, response.headers, expected_token=headers.get('authorization'), cookies=response_cookies(response), expected_revision=revision)
            if response.status != 200:
                error=ValueError('Comment request failed: HTTP '+str(response.status))
                error.status=response.status
                raise error
            data = json.loads(await response.text())
            observe(username, response.status, response.headers, data)
            if not isinstance(data, dict) or data.get('status') == 'fail':
                raise ValueError('Invalid comment response')
            return data

    def add(items):
        nonlocal complete
        if not isinstance(items, list):
            complete = False
            return set()
        ids = set()
        for item in items:
            if not isinstance(item, dict):
                complete = False
                continue
            cid = item.get('pk') or item.get('id')
            user = item.get('user') or {}
            name = user.get('username') if isinstance(user, dict) else None
            if not cid or not isinstance(name, str) or not is_valid_username(name):
                complete = False
                continue
            cid = str(cid);ids.add(cid)
            if active_ids is not None: active_ids.add(cid)
            records[cid] = (name, item.get('text') if isinstance(item.get('text'), str) else '')
            children = add(item.get('preview_child_comments', []))
            expected = item.get('child_comment_count', 0)
            if type(expected) is int and expected > len(children):
                previous_expected, previous_children = parents.get(cid, (0, set()))
                parents[cid] = (max(expected, previous_expected), previous_children | children)
        return ids

    for order in orders:
        active_ids = set()
        order_ids[order] = active_ids
        try:
            params = {'can_support_threading': 'true', 'sort_order': order}
            cursors = set()
            for _ in range(api.MAX_COMMENT_PAGES):
                data = await fetch('comments/', params)
                if (data.get('sort_order') != order or data.get('geoblocked_comment_notices')
                        or data.get('comment_filter_param') not in (None, '', 'no_filter')):
                    totals_valid = False
                total = data.get('comment_count')
                if type(total) is int and total >= 0: reported_totals.add(total)
                else: totals_valid = False
                add(data.get('comments'))
                cursor = data.get('next_min_id') or data.get('next_max_id')
                if not cursor:
                    if data.get('has_more_comments') or data.get('has_more_headload_comments'): complete = False
                    elif data.get('has_more_comments') is False and data.get('has_more_headload_comments') is False: exhausted_orders.add(order)
                    break
                key = 'min_id' if data.get('next_min_id') else 'max_id'
                if (key, str(cursor)) in cursors:
                    complete = False;break
                cursors.add((key, str(cursor)));params = {'can_support_threading':'true','sort_order':order,key:cursor}
            else: complete = False
        except Exception as error:
            logger.warning('Comment sort %s failed: %s', order, type(error).__name__)
            complete = False
            failure_status = getattr(error, 'status', 502)
            if failure_status in (401,403,429): break
    active_ids = None
    try:
        for cid, (expected, children) in ([] if failure_status in (401,403,429) else list(parents.items())):
            if len(children) >= expected: continue
            params = {};cursors = set()
            for _ in range(api.MAX_COMMENT_PAGES):
                data = await fetch('comments/'+cid+'/inline_child_comments/', params)
                children.update(add(data.get('child_comments')))
                cursor = data.get('next_min_child_cursor') or data.get('next_max_child_cursor')
                if len(children) >= expected: break
                if not cursor or str(cursor) in cursors: break
                cursors.add(str(cursor))
                params = {'min_id' if data.get('next_min_child_cursor') else 'max_id': cursor}
            if len(children) < expected: complete = False
            for ids in order_ids.values():
                if cid in ids:
                    ids.update(children)
    except Exception as error:
        logger.warning('Full comment endpoint failed: %s', type(error).__name__)
        complete = False
    # Recent pagination can terminate early with both continuation flags false.
    # Revisit only the shorter exhausted order, retaining identities across passes.
    # A repeated pass never lowers the aggregate count or proves unseen authors.
    if complete and set(orders) == {'recent', 'popular'} and len(reported_totals) == 1:
        for attempt in range(3):
            if order_ids['recent'] == order_ids['popular']:
                break
            shorter = min(order_ids, key=lambda order: len(order_ids[order]))
            retry = await fetch_complete_comments(media_id, token_record, session, orders=(shorter,))
            if retry.get('status') in (401, 403, 429):
                complete = False
                failure_status = retry['status']
                break
            if (not retry.get('ok') or retry.get('incomplete')
                    or not retry.get('pagination_verified')
                    or retry.get('reported_list_comment_count') not in reported_totals):
                break
            retry_ids = set(retry.get('comment_ids') or [])
            order_ids[shorter].update(retry_ids)
            for cid, record in zip(retry.get('comment_ids', []), retry.get('comments', [])):
                records[cid] = record
            logger.info('COMMENT_RESCAN order=%s attempt=%s unique=%s', shorter, attempt + 1, len(order_ids[shorter]))
    list_count = next(iter(reported_totals)) if len(reported_totals) == 1 else None
    # Instaloader's independent web connection can expose records absent from
    # the mobile listing. Use it only on a discrepancy, with bounded pagination.
    web_ids = set()
    web_complete = False
    supplemental_orders = []
    if (complete and type(list_count) is int and len(records) < list_count
            and {'recent', 'popular'} <= exhausted_orders):
        try:
            cursor = None
            cursors = set()
            for _ in range(api.MAX_COMMENT_PAGES):
                data = await fetch('', {'query_hash': '97b41c52301f77ce508f55e66d17620e',
                                       'variables': json.dumps({'shortcode': api_code(media_id), 'first': 50, **({'after': cursor} if cursor else {})})}, graphql=True)
                connection = data['data']['shortcode_media']['edge_media_to_parent_comment']
                if type(connection.get('count')) is not int or connection['count'] != list_count:
                    break
                edges = connection['edges']
                if not isinstance(edges, list): break
                for edge in edges:
                    node = edge['node']
                    # A missing author is not evidence of absence. Keep the
                    # original mobile completeness state on a failed fallback.
                    user = node.get('owner') or {}
                    if not node.get('id') or not is_valid_username(user.get('username', '')):
                        raise ValueError('Unattributable web comment')
                    web_ids.update(add([{'pk': node['id'], 'user': user, 'text': node.get('text', '')}]))
                    replies = node.get('edge_threaded_comments') or {}
                    if replies.get('count', 0):
                        # Do not assert a complete web listing without replies.
                        raise ValueError('Web replies require separate pagination')
                page = connection['page_info']
                if page.get('has_next_page') is False:
                    web_complete = True
                    break
                cursor = page.get('end_cursor')
                if not cursor or str(cursor) in cursors: break
                cursors.add(str(cursor))
        except Exception as error:
            logger.info('Independent comment connection unavailable: %s', type(error).__name__)
            if getattr(error, 'status', None) in (401, 403, 429):
                complete = False
                failure_status = error.status
    # These additional sort values were verified in the Android APK and live
    # traffic tests. They are recovery views, never substitutes for unfiltered
    # recent/popular scans (notably, Meta Verified-only is a restrictive filter).
    if (complete and type(list_count) is int and len(records) < list_count
            and {'recent', 'popular'} <= exhausted_orders):
        supplemental_orders = ['meta_verified', 'following', 'questions', 'follower_count']
        extra = await fetch_complete_comments(media_id, token_record, session, orders=tuple(supplemental_orders))
        for cid, record in zip(extra.get('comment_ids', []), extra.get('comments', [])):
            records[cid] = record
        if extra.get('status') in (401, 403, 429):
            complete = False
            failure_status = extra['status']
    recovery_sources = []
    recovery_status = None
    if (set(orders) == {'recent', 'popular'} and failure_status not in (401, 403, 429)
            and type(list_count) is int and len(records) < list_count):
        from app_core.comment_sources import fetch_comment_supplements
        extra = await fetch_comment_supplements(media_id, token_record, session, records, expected_count=list_count)
        recovery_sources = extra.get('sources', [])
        recovery_status = extra.get('stopped_status')
        if recovery_status in (401, 403, 429):
            complete = False
            failure_status = recovery_status
        for cid, record in zip(extra.get('comment_ids', []), extra.get('comments', [])):
            records[cid] = record
        observed = extra.get('reported_max_comment_count')
        if type(observed) is int:
            reported_totals.add(observed)
        list_count = next(iter(reported_totals)) if len(reported_totals) == 1 else None
    list_verified = bool(complete and totals_valid and {'recent', 'popular'} <= set(order_ids)
                         and type(list_count) is int and len(records) == list_count)
    visible_verified = bool(complete and totals_valid and {'recent','popular'} <= exhausted_orders
                            and len(reported_totals) == 1 and type(list_count) is int
                            and 0 < len(records) <= list_count
                            and all(ids == set(records) for ids in order_ids.values()))
    logger.info('COMMENT_PROOF complete=%s totals_valid=%s order_counts=%s records=%s reported=%s visible=%s', complete, totals_valid, {k:len(v) for k,v in order_ids.items()}, len(records), list_count, visible_verified)
    return dict(recovery_sources=recovery_sources, recovery_status=recovery_status, pagination_verified=bool(complete and totals_valid and set(orders) <= exhausted_orders), ok=complete, status=200 if complete else failure_status, incomplete=not complete,
                comments=list(records.values()), comment_ids=list(records), scanned_orders=list(orders),
                list_count_verified=list_verified, list_comment_count=list_count if list_verified else None,
                visible_count_verified=visible_verified, visible_comment_count=len(records) if visible_verified else None,
                reported_list_comment_count=list_count,
                reported_max_comment_count=max(reported_totals) if reported_totals else None,
                web_listing_complete=web_complete, web_comment_count=len(web_ids) if web_complete else None,
                supplemental_orders=supplemental_orders)


def api_code(media_id):
    """Convert the numeric media PK to the shortcode required by web GraphQL."""
    alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_'
    value = int(str(media_id).split('_')[0])
    code = ''
    while value:
        value, digit = divmod(value, 64)
        code = alphabet[digit] + code
    return code or 'A'


async def recover_comment_list(media_id, token, session, details, response):
    """Recover a partial stream through the full comment and reply endpoint."""
    details = api.reconcile_comment_total(details, response)
    comments = response.get('comments', []) if isinstance(response, dict) else response
    if isinstance(response, dict) and response.get('status') not in (None, 200):
        return details, response
    if isinstance(response, dict) and not response.get('incomplete') and api.comments_cover_total(details, comments):
        return details, response
    # A full scanner already tried the same account's recovery sources. Avoid
    # doing the entire scan twice merely because Instagram's counter is higher.
    if isinstance(response, dict) and set(response.get('scanned_orders') or []) == {'recent', 'popular'}:
        verified = response
    else:
        verified = await fetch_complete_comments(media_id, token, session)
    logger.info('COMMENT_RECOVERY expected=%s stream=%s recovered=%s complete=%s',details.get('comment_count'),len(comments),len(verified.get('comments',[])),verified.get('ok'))
    if verified.get('ok'):
        refreshed = await api.get_post_details_async(media_id, token, session)
        if refreshed and refreshed.get('comment_count_verified'):
            # A smaller later counter cannot erase an unresolved comment.
            details = dict(refreshed, comment_count=max(details.get('comment_count', 0), refreshed['comment_count']))
        details = api.reconcile_comment_total(details, verified)
        if len(verified.get('comments',[])) >= len(comments):
            response = verified
        if (not api.comments_cover_total(details, response.get('comments', []))
                and response.get('recovery_status') not in (401, 403, 429)):
            retry = await api.fetch_comment_usernames_async(media_id, token, session)
            if retry.get('ok') and not retry.get('incomplete') and api.comments_cover_total(details, retry.get('comments', [])):
                response = retry
            logger.info('COMMENT_RECOVERY retry=%s complete=%s',len(retry.get('comments',[])),api.comments_cover_total(details,response.get('comments',[])))
    if (not api.comments_cover_total(details, response.get('comments', []))
            and response.get('status') not in (401, 403, 429)
            and response.get('recovery_status') not in (401, 403, 429)):
        try:
            details, response = await recover_other_account(media_id, token, session, details, response)
        except Exception as error:
            logger.warning('Other-account comment recovery unavailable: %s', type(error).__name__)
    return details, response


async def recover_other_account(media_id, token, session, details, response):
    """Try one other already-active, authorized account without re-login.

    Account-specific visibility can differ. Merge only by actual comment PK,
    preserve the highest observed total, and never rotate to evade a rate limit.
    """
    from app_core.storage import load_tokens
    from app_core.session_state import load_from_db
    from app_core.comment_sources import fetch_comment_supplements
    records = dict(zip(response.get('comment_ids') or [], response.get('comments') or []))
    if not records or len(records) != len(response.get('comments') or []):
        return details, response
    candidates = [record for record in load_tokens()
                  if record.get('is_active') and record.get('username') != token.get('username')
                  and all(record.get(k) for k in ('token', 'user_agent', 'android_id_yeni', 'device_id'))]
    for other in candidates[:1]:
        load_from_db(other['username'])
        scan = await fetch_complete_comments(media_id, other, session, orders=('popular',))
        if scan.get('status') in (401, 403, 429):
            break
        for cid, record in zip(scan.get('comment_ids', []), scan.get('comments', [])):
            records[cid] = record
        if len(records) < details.get('comment_count', 0):
            extra = await fetch_comment_supplements(media_id, other, session, records, expected_count=details.get('comment_count'))
            for cid, record in zip(extra.get('comment_ids', []), extra.get('comments', [])):
                records[cid] = record
            scan['reported_max_comment_count'] = max(scan.get('reported_max_comment_count') or 0,
                                                      extra.get('reported_max_comment_count') or 0)
        observed = scan.get('reported_max_comment_count')
        if type(observed) is int and observed > details.get('comment_count', 0):
            details = dict(details, comment_count=observed)
        response = dict(response, comment_ids=list(records), comments=list(records.values()),
                        additional_accounts_checked=1)
        logger.info('COMMENT_ACCOUNT_RECOVERY records=%s expected=%s', len(records), details.get('comment_count'))
    return details, response


def recover_comment_list_sync(media_id, token, details, response):
    import asyncio
    async def run():
        async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session:
            return await recover_comment_list(media_id, token, session, details, response)
    return asyncio.run(run())


def fetch_complete_comments_sync(media_id, token):
    import asyncio
    async def run():
        async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session:
            return await fetch_complete_comments(media_id, token, session)
    return asyncio.run(run())
