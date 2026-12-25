import { EmailMessage } from 'cloudflare:email';

function formatDuration(downSince, now) {
  const minutes = Math.max(1, Math.round((now.getTime() - Date.parse(downSince)) / 60000));
  if (minutes < 60) {
    return `${minutes} min`;
  }
  const hours = Math.floor(minutes / 60);
  const remainder = minutes % 60;
  return remainder === 0 ? `${hours} h` : `${hours} h ${remainder} min`;
}

function buildEmail(from, to, subject, body, now) {
  return [
    `From: ${from}`,
    `To: ${to}`,
    `Subject: ${subject}`,
    `Date: ${now.toUTCString().replace('GMT', '+0000')}`,
    `Message-ID: <${crypto.randomUUID()}@${from.slice(from.lastIndexOf('@') + 1)}>`,
    'MIME-Version: 1.0',
    'Content-Type: text/plain; charset=utf-8',
    '',
    body.replace(/\r?\n/g, '\r\n'),
    '',
  ].join('\r\n');
}

async function sendAlert(env, subject, body, now) {
  await env.MAIL.send(
    new EmailMessage(
      env.ALERTS_FROM,
      env.ALERTS_EMAIL,
      buildEmail(env.ALERTS_FROM, env.ALERTS_EMAIL, subject, body, now),
    ),
  );
}

async function probe(url, pathname) {
  try {
    const response = await fetch(url, {
      redirect: 'manual',
      signal: AbortSignal.timeout(10000),
      headers: { 'User-Agent': 'project-graphite-monitor' },
      cache: 'no-store',
    });
    const { status } = response;
    await response.body?.cancel();
    if (pathname === '/health/ready' ? status === 200 : status < 500) {
      return { ok: true };
    }
    return { ok: false, reason: `HTTP ${status}` };
  } catch (error) {
    return {
      ok: false,
      reason: error instanceof Error ? `${error.name}: ${error.message}` : String(error),
    };
  }
}

async function checkTarget(url, env, downAfter, now) {
  const parsed = new URL(url);
  const [result, state] = await Promise.all([
    probe(url, parsed.pathname),
    env.STATE.get(url, 'json').then((value) => value ?? { misses: 0, downSince: null, alerted: false }),
  ]);

  if (result.ok) {
    if (state.alerted) {
      await sendAlert(
        env,
        `UP: ${parsed.host}`,
        [
          `URL: ${url}`,
          `Status: recovered (down for ${formatDuration(state.downSince, now)})`,
          `First failed (UTC): ${state.downSince}`,
          `Recovered (UTC): ${now.toISOString()}`,
        ].join('\n'),
        now,
      );
    }
    if (state.misses !== 0 || state.downSince !== null || state.alerted) {
      await env.STATE.put(url, JSON.stringify({ misses: 0, downSince: null, alerted: false }));
    }
    return;
  }

  if (state.alerted) {
    return;
  }

  const misses = state.misses + 1;
  const downSince = state.downSince ?? now.toISOString();
  const shouldAlert = misses >= downAfter;

  if (shouldAlert) {
    await sendAlert(
      env,
      `DOWN: ${parsed.host}`,
      [
        `URL: ${url}`,
        `Failure: ${result.reason}`,
        `First failed (UTC): ${downSince}`,
      ].join('\n'),
      now,
    );
  }

  await env.STATE.put(url, JSON.stringify({ misses, downSince, alerted: shouldAlert }));
}

export default {
  fetch() {
    return new Response(null, { status: 404 });
  },

  async scheduled(event, env, ctx) {
    const downAfter = Number.parseInt(env.DOWN_AFTER, 10);
    const now = new Date(event.scheduledTime);
    await Promise.all(
      JSON.parse(env.TARGETS).map(async (url) => {
        try {
          await checkTarget(url, env, downAfter, now);
        } catch (error) {
          console.error(`monitor check failed for ${url}:`, error);
        }
      }),
    );
  },
};
