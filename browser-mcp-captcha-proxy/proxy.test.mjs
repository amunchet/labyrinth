import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import { make_proxy } from './proxy.mjs';

// The tool result Playwright MCP returned when Reddit blocked the browser, and an ordinary page.
const captcha_text = [
  '### Page',
  '- Page URL: https://www.reddit.com/r/guns/',
  '- Page Title: Reddit - Prove your humanity',
  '### Snapshot',
  '- paragraph: We’re committed to safety and security. But not for bots.',
  '- checkbox "I\'m not a robot" [ref=f1e7]',
].join('\n');
const normal_text = ['### Page', '- Page URL: https://example.com/', '- Page Title: Example Domain', '### Snapshot', '- heading "Example Domain"'].join('\n');
const rpc = (text) => ({ jsonrpc: '2.0', id: 1, result: { content: [{ type: 'text', text }] } });

// Start a fake Armada, a fake Playwright MCP that answers with `reply(res)`, and the proxy between them.
async function start(reply) {
  const armada_posts = [];
  const upstream_headers = [];
  const armada = http.createServer((req, res) => {
    let body = '';
    req.on('data', (chunk) => (body += chunk));
    req.on('end', () => {
      armada_posts.push({ path: req.url, body: JSON.parse(body) });
      res.end('{"id":"abc"}');
    });
  });
  const upstream = http.createServer((req, res) => {
    upstream_headers.push(req.headers);
    req.resume();
    req.on('end', () => reply(res));
  });
  await Promise.all([armada, upstream].map((server) => new Promise((done) => server.listen(0, '127.0.0.1', done))));
  const armada_url = `http://127.0.0.1:${armada.address().port}`;
  const proxy = make_proxy({
    upstream_host: '127.0.0.1',
    upstream_port: upstream.address().port,
    callback_prefix: `${armada_url}/api/session-callback/`,
    alert_link: `${armada_url}/`,
    cooldown_ms: 60000,
  });
  await new Promise((done) => proxy.listen(0, '127.0.0.1', done));
  const servers = [proxy, upstream, armada];
  return {
    armada_posts,
    upstream_headers,
    armada_url,
    call: async (callback = `${armada_url}/api/session-callback/tok-0123456789`) => {
      const res = await fetch(`http://127.0.0.1:${proxy.address().port}/mcp`, {
        method: 'POST',
        headers: { 'content-type': 'application/json', 'x-armada-callback': callback },
        body: '{}',
      });
      return { status: res.status, headers: res.headers, text: await res.text() };
    },
    close: () => Promise.all(servers.map((server) => new Promise((done) => { server.close(done); server.closeAllConnections(); }))),
  };
}

// Answer as an SSE stream, cut into three network chunks, the first cut inside a multi-byte character.
const sse_reply = (text) => (res) => {
  const body = Buffer.from(`event: message\ndata: ${JSON.stringify(rpc(text))}\n\n`);
  const cut = body.indexOf('’') + 1;
  const parts = [body.subarray(0, cut), body.subarray(cut, cut + 40), body.subarray(cut + 40)];
  res.writeHead(200, { 'content-type': 'text/event-stream' });
  parts.forEach((part, index) => setTimeout(() => (index === parts.length - 1 ? res.end(part) : res.write(part)), index * 15));
};
const json_reply = (text) => (res) => res.writeHead(200, { 'content-type': 'application/json' }).end(JSON.stringify(rpc(text)));
const sse_message = (text) => JSON.parse(/^data: (.*)$/m.exec(text)[1]);
const settle = () => new Promise((done) => setTimeout(done, 150));

test('an SSE tool result with a CAPTCHA gets the notice and alerts the session once', async () => {
  const stack = await start(sse_reply(captcha_text));
  const { text } = await stack.call();
  const content = sse_message(text).result.content;
  assert.equal(content.length, 2);
  assert.equal(content[0].text, captcha_text);
  assert.match(content[1].text, /CAPTCHA detected on www\.reddit\.com/);
  assert.match(content[1].text, /Request completed/);

  await settle();
  assert.equal(stack.armada_posts.length, 1);
  const [post] = stack.armada_posts;
  assert.equal(post.path, '/api/session-callback/tok-0123456789');
  assert.equal(post.body.url, `${stack.armada_url}/`);
  assert.match(post.body.title, /CAPTCHA/);
  assert.match(post.body.message, /www\.reddit\.com/);
  assert.equal(stack.upstream_headers[0]['x-armada-callback'], undefined, 'the callback is a credential and must not reach the browser MCP');
  await stack.close();
});

test('a JSON tool result with a CAPTCHA gets the notice and a correct content-length', async () => {
  const stack = await start(json_reply(captcha_text));
  const { text, headers } = await stack.call();
  assert.equal(JSON.parse(text).result.content.length, 2);
  assert.equal(Number(headers.get('content-length')), Buffer.byteLength(text));
  await stack.close();
});

test('an ordinary page passes through untouched and alerts nobody', async () => {
  const stack = await start(json_reply(normal_text));
  const { text } = await stack.call();
  assert.equal(text, JSON.stringify(rpc(normal_text)));
  await settle();
  assert.equal(stack.armada_posts.length, 0);
  await stack.close();
});

test('a callback outside the Armada address is never called and the agent is told nobody was alerted', async () => {
  const stack = await start(json_reply(captcha_text));
  const { text } = await stack.call('http://127.0.0.1:9/api/session-callback/tok-0123456789');
  assert.match(JSON.parse(text).result.content[1].text, /nobody has been alerted/);
  await settle();
  assert.equal(stack.armada_posts.length, 0);
  await stack.close();
});

test('a request without a callback header still gets the notice', async () => {
  const stack = await start(json_reply(captcha_text));
  const { text } = await stack.call('');
  assert.match(JSON.parse(text).result.content[1].text, /nobody has been alerted/);
  await stack.close();
});

test('repeated CAPTCHA results inside the cooldown alert once', async () => {
  const stack = await start(json_reply(captcha_text));
  await stack.call();
  await stack.call();
  await settle();
  assert.equal(stack.armada_posts.length, 1);
  await stack.close();
});

test('an unreachable browser MCP answers 502', async () => {
  const proxy = make_proxy({ upstream_host: '127.0.0.1', upstream_port: 9, callback_prefix: 'https://x/', alert_link: 'https://x/', cooldown_ms: 1 });
  await new Promise((done) => proxy.listen(0, '127.0.0.1', done));
  const res = await fetch(`http://127.0.0.1:${proxy.address().port}/mcp`, { method: 'POST', body: '{}' });
  assert.equal(res.status, 502);
  proxy.closeAllConnections();
  proxy.close();
});
