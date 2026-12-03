/* Attach CSRF only to same-origin writes; never leak it to remote requests. */
(() => {
    const original = window.fetch;
    window.fetch = function (input, options) {
        const opts = Object.assign({}, options);
        const request = input instanceof Request ? input : null;
        const url = new URL(request ? request.url : input, window.location.href);
        const method = String(opts.method || (request && request.method) || 'GET').toUpperCase();
        if (url.origin === window.location.origin && !['GET', 'HEAD', 'OPTIONS'].includes(method)) {
            const token = document.querySelector('meta[name="csrf-token"]')?.content;
            if (token) {
                opts.headers = new Headers(opts.headers || (request && request.headers) || {});
                opts.headers.set('X-CSRFToken', token);
            }
        }
        return original.call(this, input, opts);
    };
})();
