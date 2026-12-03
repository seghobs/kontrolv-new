"""A separate, read-only Instagram analysis for one member and one group day."""
import asyncio
from datetime import datetime, timedelta
import re
import aiohttp
from flask import Blueprint, request, jsonify, render_template, abort, session
from app_core import jobs
from app_core.validators import normalize_username

member_bp=Blueprint('member_analysis',__name__)


@member_bp.before_request
def authorize_writes():
    if request.method == 'POST' and not session.get('admin_logged_in'):
        return jsonify(error='Bu işlem için yönetici girişi gerekli.'), 401


def member_comments(response, username):
    records = response.get('comments')
    if not isinstance(records, (list, tuple)):
        return [], 0, False
    matches = []
    count = 0
    complete = not response.get('incomplete')
    for record in records:
        if not isinstance(record, (list, tuple)) or len(record) != 2 or not isinstance(record[0], str) or not record[0].strip():
            complete = False
            continue
        user, text = record
        count += 1
        if normalize_username(user) == username:
            matches.append(text if isinstance(text, str) else '')
    return matches, count, complete

@member_bp.post('/api/member_analysis/direct')
def start_direct():
    from app_core.validators import is_valid_username
    data = request.get_json(silent=True) or {}
    username = normalize_username(str(data.get('username', '')))
    tid = str(data.get('thread_id', ''))
    date = str(data.get('date', ''))
    end_date = str(data.get('end_date') or date)
    if not is_valid_username(username) or not re.fullmatch(r'\d{1,100}', tid):
        return jsonify(error='Geçerli bir kullanıcı adı ve grup seçin.'), 400
    try:
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', date): raise ValueError()
        if not 0 <= (datetime.strptime(end_date, '%Y-%m-%d') - datetime.strptime(date, '%Y-%m-%d')).days <= 30: raise ValueError()
    except ValueError:
        return jsonify(error='Geçerli, en fazla 31 günlük tarih aralığı seçin.'), 400
    payload = dict(dual_check=True, username=username, date=date, end_date=end_date, thread_id=tid,
                   check_likes=False, skip_owner=bool(data.get('skip_owner', True)))
    # Direct entry uses the same unfinished-job deduplication as report entry.
    import json, time, uuid, hashlib
    with jobs.transaction() as conn:
        key = 'member-direct:' + hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        row = conn.execute("SELECT id FROM jobs WHERE dedupe_key=? AND state IN ('queued','running','cancelling')", (key,)).fetchone()
        if row: identifier = row['id']
        else:
            conn.execute('UPDATE jobs SET dedupe_key=NULL WHERE dedupe_key=?', (key,))
            identifier = uuid.uuid4().hex; now = time.time()
            conn.execute('INSERT INTO jobs(id,kind,payload,created,updated,available,dedupe_key,message) VALUES (?,?,?,?,?,?,?,?)',
                         (identifier, 'member', json.dumps(payload), now, now, now, key, 'Üye analizi hazırlanıyor.'))
    return jsonify(success=True, job_id=identifier, result_url='/member-analysis/'+identifier)


@member_bp.post('/api/member_analysis/<source_id>')
def start(source_id):
    source=jobs.get_job(source_id)
    if not source or source['state']!='completed': abort(404)
    data=request.get_json(silent=True) or {}
    username=normalize_username(str(data.get('username','')))
    date=str(data.get('date',''))
    try:
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}',date): raise ValueError()
        datetime.strptime(date,'%Y-%m-%d')
    except ValueError: return jsonify(error='Geçerli bir tarih seçin.'),400
    end_date = str(data.get('end_date') or date)
    try:
        end = datetime.strptime(end_date, '%Y-%m-%d')
        if not 0 <= (end - datetime.strptime(date, '%Y-%m-%d')).days <= 30: raise ValueError()
    except ValueError: return jsonify(error='Tarih aralığı en fazla 31 gün olabilir.'),400
    result=source['result'] or {}
    members={normalize_username(u) for u in result.get('group',[])}
    members.update(normalize_username(u) for u in result.get('user_missing_posts',{}))
    members.update(normalize_username(u) for u in result.get('all_commented',[]))
    tid=result.get('thread_id') or source['payload'].get('thread_id')
    if not tid or username not in members: return jsonify(error='Bu sonuç için geçerli bir üye ve grup gerekli.'),400
    payload={'dual_check':True,'username':username,'date':date,'thread_id':str(tid),'check_likes':bool(result.get('check_likes',source['payload'].get('check_likes',False)))}
    payload.update(end_date=end_date, skip_owner=bool(data.get('skip_owner', True)))
    # Every explicit analysis is fresh; duplicate clicks reuse only an unfinished record.
    import json,time,uuid
    with jobs.transaction() as conn:
        key='member-dual:'+source_id+':'+username+':'+date+':'+end_date+':'+str(payload['skip_owner'])
        row=conn.execute("SELECT id FROM jobs WHERE dedupe_key=? AND state IN ('queued','running','cancelling')",(key,)).fetchone()
        if row: identifier=row['id']
        else:
            conn.execute('UPDATE jobs SET dedupe_key=NULL WHERE dedupe_key=?',(key,))
            identifier=uuid.uuid4().hex;now=time.time()
            conn.execute('INSERT INTO jobs(id,kind,payload,created,updated,available,parent_id,dedupe_key,message) VALUES (?,?,?,?,?,?,?,?,?)',
                (identifier,'member',json.dumps(payload),now,now,now,source_id,key,'Üye analizi hazırlanıyor.'))
    return jsonify(success=True,job_id=identifier,result_url='/member-analysis/'+identifier)

@member_bp.post('/api/member_analysis/<identifier>/refresh')
@member_bp.post('/api/member_analysis/<identifier>/retry-unknown')
def retry_unknown(identifier):
    import json, time, uuid
    source = jobs.get_job(identifier)
    if not source or source['kind'] != 'member' or source['state'] != 'completed': abort(404)
    result = source['result'] or {}
    reports = [result.get('comment_report', {}), result.get('like_report', {})] if result.get('dual_check') else [result]
    refresh = request.path.endswith('/refresh')
    if not refresh and result.get('analysis_version', 0) < 2:
        return jsonify(error='Önceki sürüm raporunu önce yeniden doğrulayın.'), 400
    if not refresh and not any(row.get('state') == 'unknown' for report in reports for row in report.get('rows', [])):
        return jsonify(error='Tekrar kontrol edilecek belirsiz sonuç yok.'), 400
    payload = {k:v for k,v in source['payload'].items() if k not in ('_job_id', 'retry_source')}
    if not refresh: payload['retry_source'] = identifier
    with jobs.transaction() as conn:
        key = ('member-refresh:' if refresh else 'member-unknown:') + identifier
        row = conn.execute("SELECT id FROM jobs WHERE dedupe_key=? AND state IN ('queued','running','cancelling')", (key,)).fetchone()
        if row: new_id = row['id']
        else:
            conn.execute('UPDATE jobs SET dedupe_key=NULL WHERE dedupe_key=?', (key,))
            new_id = uuid.uuid4().hex; now = time.time()
            conn.execute('INSERT INTO jobs(id,kind,payload,created,updated,available,parent_id,dedupe_key,message) VALUES (?,?,?,?,?,?,?,?,?)',
                         (new_id,'member',json.dumps(payload),now,now,now,identifier,key,'Belirsiz sonuçlar tekrar kontrol ediliyor.'))
    return jsonify(success=True, job_id=new_id, result_url='/member-analysis/'+new_id)


@member_bp.get('/member-analysis/<identifier>')
def page(identifier):
    job=jobs.get_job(identifier)
    if not job or job['kind']!='member':abort(404)
    return render_template('member_analysis.html',job=job,status=jobs.public_status(job))


def run(payload, progress):
    from app_core.token_service import get_working_active_token,fetch_group_media_with_failover
    from app_core.instagram_api import fetch_comment_usernames_async,fetch_liker_usernames_async,get_post_details_async
    from donustur import donustur
    progress(0,1,'Seçilen günün tüm paylaşımları alınıyor…')
    token=get_working_active_token()
    if not token:raise ValueError('Geçerli bir Instagram oturumu bulunamadı.')
    prior_reports = {}
    if payload.get('retry_source'):
        prior = jobs.get_job(payload['retry_source'])
        if not prior or prior['kind'] != 'member' or prior['state'] != 'completed':
            raise ValueError('Önceki analiz bulunamadı.')
        result = prior['result'] or {}
        reports = [result.get('comment_report', {}), result.get('like_report', {})] if result.get('dual_check') else [result]
        prior_reports = {bool(r.get('check_likes')): {row['url']: row for row in r.get('rows', [])} for r in reports}
    posts=[];seen=set()
    start = datetime.strptime(payload['date'],'%Y-%m-%d')
    end = datetime.strptime(payload.get('end_date') or payload['date'],'%Y-%m-%d')
    if not 0 <= (end-start).days <= 30: raise ValueError('Geçersiz tarih aralığı.')
    if prior_reports:
        originals = next(iter(prior_reports.values()))
        posts = [{'url':r['url'], 'username':r.get('sender', '')} for r in originals.values()]
    else:
        for offset in range((end-start).days+1):
            date = start + timedelta(days=offset)
            media=fetch_group_media_with_failover(payload['thread_id'],date,token_record=token,complete=True)
            if not media.get('ok'):raise ValueError('Günün tüm paylaşımları alınamadı; analiz tamamlanmadı.')
            for post in media.get('posts',[]):
                code=donustur(post.get('url',''))
                key=str(code) if code else post.get('url','')
                if key in seen:continue
                seen.add(key);posts.append({**post,'shared_at':date.isoformat()})
    username=normalize_username(payload['username']);likes=payload['check_likes'];done=0
    from app_core.followup import read, write
    checkpoint_key='member-checkpoint-v2:'+str(payload.get('_job_id',''))
    saved=read(checkpoint_key,{}) if payload.get('_job_id') else {}
    async def scan():
        from app_core.account_limits import ensure_available, AccountLimited
        stopped = False
        metadata = {}
        async def details_for(mid):
            if mid not in metadata:
                metadata[mid] = await get_post_details_async(mid, token, session) or {}
            return metadata[mid]
        def guard(response=None):
            nonlocal stopped
            ensure_available(token.get('username', ''))
            if response and (response.get('status') in (401,403,429) or response.get('rate_limited')):
                stopped = True
                raise AccountLimited('Instagram kontrolü durdurdu; kalan sonuçlar doğrulanamadı.')
        sem=asyncio.Semaphore(4)
        async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session:
            async def check(post, likes):
                nonlocal stopped
                previous = prior_reports.get(likes, {}).get(post['url'])
                if previous and previous.get('state') != 'unknown':
                    return {**previous, 'reused': True}
                row={'url':post['url'],'sender':post.get('username',''),'state':'unknown','comments':[], 'checked_at':__import__('time').time(), 'reason':'Veriler tam doğrulanamadı.'}
                if payload.get('skip_owner') and normalize_username(post.get('username','')) == username:
                    row.update(state='excluded', reason='Kendi paylaşımı')
                    return row
                try:
                    if stopped:
                        row['reason'] = 'Instagram kısıtlaması nedeniyle kontrol durduruldu.'
                        return row
                    guard()
                    mid=donustur(post['url'])
                    if not mid: raise ValueError('Geçersiz paylaşım bağlantısı.')
                    if likes:
                        response=await fetch_liker_usernames_async(mid,token,session) or {}
                        users={normalize_username(u) for u in response.get('usernames',[]) if u}
                        if username in users:row['state']='present'
                        elif response.get('ok'):
                            guard(response)
                            details=await details_for(mid)
                            guard(details)
                            count=(details or {}).get('like_count')
                            if (details or {}).get('like_count_verified') and isinstance(count,int) and count>=0 and len(users)>=count: row['state']='missing'
                        guard(response)
                    else:
                        details = await details_for(mid)
                        guard(details)
                        if details.get('comments_disabled') is True:
                            row.update(state='excluded', reason='Yorumları kapalı')
                            return row
                        response=await fetch_comment_usernames_async(mid,token,session) or {}
                        row['comments'], obtained_count, complete = member_comments(response, username)
                        if row['comments']: row['state'] = 'present'
                        guard(response)
                        count = details.get('comment_count')
                        if not row['comments'] and (not response.get('ok') or not complete or
                                not details.get('comment_count_verified') or type(count) is not int or obtained_count < count):
                            from app_core.comment_verification import fetch_complete_comments
                            verified = await fetch_complete_comments(mid, token, session)
                            if verified.get('ok'):
                                from app_core.instagram_api import reconcile_comment_total
                                details = reconcile_comment_total(details, verified)
                                if details.get('comment_count_notice'): row['reason'] = details['comment_count_notice']
                                response = verified
                                row['comments'], obtained_count, complete = member_comments(response, username)
                            else:
                                found, _, _ = member_comments(verified, username)
                                if found: row['comments'] = found
                            if row['comments']: row['state'] = 'present'
                            guard(verified)

                        if row['comments']:row['state']='present'
                        elif response.get('ok') and complete:
                            count = details.get('comment_count')
                            if details.get('comment_count_verified') and type(count) is int and count >= 0 and obtained_count >= count:
                                row['state'] = 'missing'
                            else:
                                row['reason'] = 'Yorum listesi toplam yorum sayısıyla doğrulanamadı; üye eksik sayılmadı.'
                except AccountLimited as error:
                    stopped = True
                    row['reason'] = str(error)
                except Exception:
                    row['state']='unknown'
                if row['state'] != 'unknown': row['reason'] = 'Güncel Instagram verisiyle kontrol edildi.'
                return row
            async def one(post):
                nonlocal done
                async with sem:
                    if post['url'] in saved:
                        done+=1;progress(done,max(1,len(posts)),'Önceki tamamlanan paylaşım korundu.')
                        return saved[post['url']]
                    if payload.get('dual_check'):
                        # Independent outcomes; a failure in one mode never hides the other.
                        result = (await check(post, False), await check(post, True))
                    else:
                        result = await check(post, likes)
                    saved[post['url']]=result
                    if payload.get('_job_id'):write(checkpoint_key,saved)
                    done+=1;progress(done,max(1,len(posts)),f'{done}/{len(posts)} paylaşım kontrol edildi.')
                    return result
            return await asyncio.gather(*(one(post) for post in posts))
    rows=asyncio.run(scan())
    def report(items, mode):
        return {**payload,'analysis_version':2,'check_likes':mode,'rows':items,'total':len(items),'counts':{s:sum(r['state']==s for r in items) for s in ('present','missing','unknown','excluded')}}
    if payload.get('dual_check'):
        return {**payload,'analysis_version':2,'total':len(rows),'comment_report':report([r[0] for r in rows],False),'like_report':report([r[1] for r in rows],True)}
    return report(rows,likes)
