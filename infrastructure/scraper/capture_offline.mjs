// Preload for the Node and Python redo tests. No browser or external requests.
import { appendFileSync } from 'node:fs';
import { chromium } from 'playwright';

chromium.launch = async () => ({ newContext: async () => ({}), close: async () => {} });
globalThis.fetch = async url => {
  appendFileSync(process.env.TRACE, url + '\n');
  if (url.endsWith('/1')) return new Response('Stop', { status: 403, headers: { 'cf-mitigated': 'challenge' } });
  if (url.endsWith('/export/pdf')) return new Response('Login', { headers: { 'content-type': 'text/html' } });
  return new Response('%PDF-1.4', { headers: { 'content-type': 'application/pdf' } });
};
