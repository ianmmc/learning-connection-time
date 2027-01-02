// Preload for the capture CLI tests. Neither transport can reach the network.
import { appendFileSync } from 'node:fs';
import { chromium } from 'playwright';

const log = line => appendFileSync(process.env.TRACE, line + '\n');
let paused;
chromium.launch = async () => ({
  newBrowserCDPSession: async () => ({ on() {}, async send() {} }),
  newContext: async () => ({
    async route() {},
    async routeWebSocket() {},
    newPage: async () => ({
      on() {},
      async goto(url) {
        log('browser ' + url);
        paused({ requestId: '1', frameId: 'main', resourceType: 'Document',
          request: { url: 'http://www.test.invalid/redirect' } });
      },
      async close() {},
    }),
    newCDPSession: async () => ({
      on(event, fn) { if (event === 'Fetch.requestPaused') paused = fn; },
      async send(method) {
        if (method === 'Target.getTargetInfo') return { targetInfo: {} };
        if (method === 'Page.getFrameTree') return { frameTree: { frame: { id: 'main' } } };
        if (method.startsWith('Fetch.') && method !== 'Fetch.enable') log(method);
      },
    }),
  }),
  close: async () => {},
});

globalThis.fetch = async url => {
  log(url);
  const { pathname, hostname } = new URL(url);
  if (pathname === '/live' || url === 'https://live-probe.invalid/') return Response.redirect('https://test.invalid/block');
  if (hostname === 'redirect.invalid' && pathname === '/') return Response.redirect('https://test.invalid/');
  if (pathname === '/in-flight') {
    await new Promise(resolve => setTimeout(resolve, 50));
    return new Response('Home', { headers: { 'content-type': 'text/html' } });
  }
  if (pathname === '/deadline') {
    const now = Date.now();
    Date.now = () => now + 60000;
  }
  if (pathname === '/go') return Response.redirect('https://www.test.invalid/new');
  if (pathname === '/render') return new Response('Home', { headers: { 'content-type': 'text/html' } });
  if (url.endsWith('format=csv')) return new Response('school,time');
  if (pathname === '/body') {
    return new Response('<p>Performing security verification</p>',
      { status: 403, headers: { 'content-type': 'text/html' } });
  }
  if (['/block', '/deadline'].includes(pathname) || hostname === 'probe.invalid') {
    return new Response('Stop', { status: 403, headers: { 'cf-mitigated': 'challenge' } });
  }
  const response = new Response('%PDF-1.4', { headers: { 'content-type': 'application/pdf' } });
  Object.defineProperty(response, 'url', { value: url });
  return response;
};
