// Proxy in front of Playwright MCP. When a tool result shows a CAPTCHA it tells the agent
// to stop and alerts a person through the calling session's Armada callback.
import http from 'node:http';
import { pathToFileURL } from 'node:url';

const TITLE_RE = /prove your humanity|just a moment|attention required|verify you are (a )?human|are you a (robot|human)|robot check|human verification|pardon our interruption/i;
const BODY_RES = [
  /checkbox "I['’]m not a robot"/i,
  /heading "[^"]*(prove your humanity|verify you are (a )?human|are you a (robot|human))/i,
  /verify you are human by completing/i,
  /checking if the site connection is secure/i,
  /press (&|and) hold/i,
  /challenges\.cloudflare\.com|cf-turnstile|hcaptcha\.com|google\.com\/recaptcha/i,
];
const HOP_BY_HOP = ['connection', 'keep-alive', 'transfer-encoding', 'upgrade', 'te', 'trailer', 'proxy-authenticate', 'proxy-authorization'];
const TOKEN_RE = /^[A-Za-z0-9_-]{8,128}$/;

const log = (event, fields = {}) => console.log(JSON.stringify({ time: new Date().toISOString(), event, ...fields }));

// Build the proxy server. config: listen_host/port, upstream_host/port, callback_prefix, alert_link, cooldown_ms.
export function make_proxy(config, fetch_fn = fetch) {
  const last_alert = new Map();

  // Append the stop-and-wait notice to every tool result that shows a CAPTCHA and alert once per cooldown.
  // Returns true when the message was changed. The callback URL is a credential: it is never logged.
  function transform(message, callback) {
    let changed = false;
    for (const msg of Array.isArray(message) ? message : [message]) {
      const items = msg?.result?.content;
      if (!Array.isArray(items)) continue;
      const text = items.filter((item) => item.type === 'text').map((item) => item.text).join('\n');
      const title = /^- Page Title: (.*)$/m.exec(text)?.[1] ?? '';
      if (!TITLE_RE.test(title) && !BODY_RES.some((re) => re.test(text))) continue;

      const host = /^- Page URL: https?:\/\/([^/\s]+)/m.exec(text)?.[1] ?? 'an unknown site';
      const can_alert = callback.startsWith(config.callback_prefix) && TOKEN_RE.test(callback.slice(config.callback_prefix.length));
      const notice = `CAPTCHA detected on ${host}. Do not try to solve, click through or bypass it. ` + (can_alert
        ? 'A person has been alerted in Armada and will solve it in the live browser desktop. Stop now and wait; when you are told "[Armada] Request completed", take a new snapshot and continue.'
        : 'No Armada callback was available, so nobody has been alerted: tell the user a CAPTCHA needs solving in the live browser desktop, then wait for them.');
      items.push({ type: 'text', text: notice });
      changed = true;
      log('captcha', { host, alert: can_alert ? 'allowed' : 'no_callback' });

      const now = Date.now();
      if (!can_alert || now - (last_alert.get(callback) ?? 0) < config.cooldown_ms) continue;
      last_alert.set(callback, now);
      for (const [key, time] of last_alert) if (now - time >= config.cooldown_ms) last_alert.delete(key);
      fetch_fn(callback, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({
          url: config.alert_link,
          title: 'Browser needs a human: CAPTCHA',
          message: `The shared browser hit a CAPTCHA on ${host}. Open the live browser desktop in Armada, solve it, then press Done so the agent can carry on.`,
        }),
        signal: AbortSignal.timeout(10000),
      }).then((res) => log('alert', { host, status: res.status }), (err) => log('alert_failed', { host, error: String(err) }));
    }
    return changed;
  }

  return http.createServer((req, res) => {
    if (req.url === '/healthz') {
      res.end('ok');
      return;
    }
    const callback = String(req.headers['x-armada-callback'] ?? '');
    const headers = Object.fromEntries(Object.entries(req.headers).filter(([key]) => !HOP_BY_HOP.includes(key) && key !== 'x-armada-callback'));
    headers.host = `${config.upstream_host}:${config.upstream_port}`;
    headers['accept-encoding'] = 'identity';

    const upstream = http.request({ host: config.upstream_host, port: config.upstream_port, method: req.method, path: req.url, headers }, (up_res) => {
      const res_headers = Object.fromEntries(Object.entries(up_res.headers).filter(([key]) => !HOP_BY_HOP.includes(key)));
      const type = up_res.headers['content-type'] ?? '';
      const is_sse = type.includes('event-stream');
      if (req.method !== 'POST' || !(is_sse || type.includes('json'))) {
        res.writeHead(up_res.statusCode, res_headers);
        up_res.pipe(res);
        return;
      }

      if (is_sse) {
        // One SSE event: rewrite its JSON-RPC payload if it shows a CAPTCHA.
        const rewrite = (event) => {
          const lines = event.split(/\r?\n/);
          const data = lines.filter((line) => line.startsWith('data:')).map((line) => line.slice(5).replace(/^ /, ''));
          if (!data.length) return event;
          let message;
          try {
            message = JSON.parse(data.join('\n'));
          } catch {
            return event; // not a JSON-RPC message (e.g. an endpoint announcement)
          }
          if (!transform(message, callback)) return event;
          return [...lines.filter((line) => !line.startsWith('data:')), `data: ${JSON.stringify(message)}`].join('\n');
        };
        res.writeHead(up_res.statusCode, res_headers);
        const decoder = new TextDecoder();
        let pending = '';
        up_res.on('data', (chunk) => {
          pending += decoder.decode(chunk, { stream: true });
          const events = pending.split(/\r?\n\r?\n/);
          pending = events.pop();
          for (const event of events) res.write(`${rewrite(event)}\n\n`);
        });
        up_res.on('end', () => {
          if (pending) res.write(rewrite(pending));
          res.end();
        });
        return;
      }

      const chunks = [];
      up_res.on('data', (chunk) => chunks.push(chunk));
      up_res.on('end', () => {
        let body = Buffer.concat(chunks);
        try {
          const message = JSON.parse(body.toString('utf8'));
          if (transform(message, callback)) body = Buffer.from(JSON.stringify(message));
        } catch (err) {
          log('json_parse_failed', { error: String(err) });
        }
        res_headers['content-length'] = body.length;
        res.writeHead(up_res.statusCode, res_headers);
        res.end(body);
      });
    });
    upstream.on('error', (err) => {
      log('upstream_error', { error: String(err) });
      if (res.headersSent) res.destroy();
      else res.writeHead(502, { 'content-type': 'text/plain' }).end('upstream unreachable');
    });
    res.on('close', () => upstream.destroy());
    req.pipe(upstream);
  });
}

if (import.meta.url === pathToFileURL(process.argv[1]).href) {
  const armada_url = (process.env.ARMADA_URL ?? '').replace(/\/+$/, '');
  if (!armada_url.startsWith('https://')) throw new Error('ARMADA_URL must be set to the https address of the Armada Flagship');
  const config = {
    listen_host: process.env.LISTEN_HOST ?? '10.1.2.1',
    listen_port: Number(process.env.LISTEN_PORT ?? 8941),
    upstream_host: process.env.UPSTREAM_HOST ?? '10.1.2.5',
    upstream_port: Number(process.env.UPSTREAM_PORT ?? 8931),
    callback_prefix: `${armada_url}/api/session-callback/`,
    alert_link: `${armada_url}/`,
    cooldown_ms: Number(process.env.ALERT_COOLDOWN_SECONDS ?? 60) * 1000,
  };
  make_proxy(config).listen(config.listen_port, config.listen_host, () => log('listening', { host: config.listen_host, port: config.listen_port }));
}
