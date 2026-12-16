// Public write-only endpoint. Never forward caller headers or return GitHub error bodies.
const reject = status => new Response(null, { status });

function upstreamFailure(stage, status) {
  console.error(`inbox-failure ${stage} ${status}`);
  return reject(502);
}

// Use GitHub as the only store. Group open crashes by version, exception and code site.
// A closed issue is deliberately not reused if the crash recurs.
async function openCrash(repo, headers, signature) {
  for (let page = 1; ; page++) {
    const url = `${repo}/issues?state=open&per_page=100&sort=updated&direction=desc&page=${page}`;
    const response = await fetch(url, { headers, redirect: 'manual' });
    if (!response.ok) return upstreamFailure('lookup', response.status);
    const issues = await response.json();
    for (const issue of issues) {
      if (issue.pull_request || !issue.title.startsWith(`${signature} ×`)) continue;
      const count = issue.title.slice(signature.length + 2);
      if (/^[1-9][0-9]{0,9}$/.test(count) && Number.isSafeInteger(issue.number)) {
        return { number: issue.number, count: Number(count) };
      }
    }
    if (issues.length < 100) return null;
  }
}

export default {
  async fetch(request, env) {
    if (new URL(request.url).pathname !== '/bugs') return reject(404);
    if (request.method !== 'POST') return reject(405);
    if (!/^text\/markdown(?:;\s*charset=utf-8)?$/i.test(request.headers.get('content-type'))) return reject(415);
    const size = Number(request.headers.get('content-length'));
    if (!Number.isSafeInteger(size) || size <= 0) return reject(411);
    if (size > 65536) return reject(413);
    if (!env.GITHUB_TOKEN || !/^[\w-]+\/[\w.-]+$/.test(env.GITHUB_REPO)) return reject(503);

    let stage = 'intake';
    try {
      const key = request.headers.get('cf-connecting-ip') || 'unknown';
      if (!(await env.BUG_LIMIT.limit({ key })).success) return reject(429);
      const data = await request.arrayBuffer();
      if (data.byteLength !== size) return reject(400);
      let text;
      try {
        text = new TextDecoder('utf-8', { fatal: true }).decode(data);
      } catch {
        return reject(400);
      }
      if (!text.startsWith('## What happened\n') || !text.includes('\n## Diagnostics\n')) return reject(400);
      // Indent every line as literal text: no embedded images, mentions or active Markdown.
      const body = text.replace(/\r\n?/g, '\n').split('\n').map(line => `    ${line}`).join('\n');
      if (body.length > 65536) return reject(413);

      const repo = `https://api.github.com/repos/${env.GITHUB_REPO}`;
      const headers = {
        'User-Agent': 'Entity-Bug-Inbox',
        'Accept': 'application/vnd.github+json',
        'X-GitHub-Api-Version': '2026-03-10',
        'Authorization': `Bearer ${env.GITHUB_TOKEN}`,
      };
      stage = 'metadata';
      // This Workers compatibility date supports manual, not error. Reject 3xx below.
      const info = await fetch(repo, { headers, redirect: 'manual' });
      if (!info.ok) return upstreamFailure(stage, info.status);
      const metadata = await info.json();
      if (metadata.visibility !== 'private' || !metadata.has_issues || metadata.archived) return reject(503);
      const signature = /^## What happened\n(Crash: [\w.+-]+ [A-Za-z]+ entity(?:_adapters)?\.[\w.]+:\d+)\n\n## Diagnostics\n/.exec(text)?.[1];
      stage = 'lookup';
      const prior = signature ? await openCrash(repo, headers, signature) : null;
      if (prior instanceof Response) return prior;
      const title = signature ? `${signature} ×${(prior?.count ?? 0) + 1}` : `Entity bug · ${new Date().toISOString()}`;
      stage = prior ? 'increment' : 'issue';
      const issue = await fetch(`${repo}/issues${prior ? `/${prior.number}` : ''}`, {
        method: prior ? 'PATCH' : 'POST', redirect: 'manual', headers: { ...headers, 'Content-Type': 'application/json' },
        body: JSON.stringify(prior ? { title } : { title, body }),
      });
      if (issue.status !== (prior ? 200 : 201)) return upstreamFailure(stage, issue.status);
      const { number } = await issue.json();
      if (!Number.isSafeInteger(number) || number < 1) return upstreamFailure('receipt', issue.status);
      return new Response(`#${number}`, { status: 201, headers: { 'Cache-Control': 'no-store' } });
    } catch {
      return upstreamFailure(stage, 'exception');
    }
  },
};
