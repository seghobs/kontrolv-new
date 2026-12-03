const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const calls = [];
const window = {
    location: {href: 'https://app.example.test/', origin: 'https://app.example.test'},
    fetch(input, options) { calls.push({input, options}); return Promise.resolve({ok: true}); }
};
vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../static/js/csrf.js'), 'utf8'), {
    window, document: {querySelector: () => ({content: 'synthetic-csrf'})}, URL, Request, Headers
});
for (const method of ['POST', 'PUT', 'PATCH', 'DELETE']) {
    window.fetch('/api/test', {method, headers: {'Content-Type': 'application/json'}});
    const headers = calls.at(-1).options.headers;
    assert.equal(headers.get('X-CSRFToken'), 'synthetic-csrf');
    assert.equal(headers.get('Content-Type'), 'application/json');
}
window.fetch('https://remote.example.test/', {method: 'POST'});
assert.equal(calls.at(-1).options.headers, undefined);
window.fetch('/api/test');
assert.equal(calls.at(-1).options.headers, undefined);
window.fetch(new Request('https://app.example.test/api/test', {method: 'POST', headers: {'X-Test':'kept'}}));
assert.equal(calls.at(-1).options.headers.get('X-CSRFToken'), 'synthetic-csrf');
assert.equal(calls.at(-1).options.headers.get('X-Test'), 'kept');
console.log('CSRF same-origin, write methods and Request object checks passed.');
