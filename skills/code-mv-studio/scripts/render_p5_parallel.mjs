#!/usr/bin/env node
/**
 * 高能效 Puppeteer + p5.js 2.5D 立体绘本并发渲染器（路线 B 标准参考脚本）。
 *
 * 相比历史单脚本的 4 项算力与并行优化：
 *   1. 自动探测硬件 H.264 编码器（macOS VideoToolbox / NVENC / QSV），软编回退按 worker 封顶 -threads，
 *      消除 4 路 Chrome 与 4×N 线程 libx264 争抢同一套 CPU 核心的问题；
 *   2. 按主机内存、CPU 核数与 --parallel-agents 动态核算 worker 数量，支持多 Agent 并行不抖动 swap；
 *   3. 支持 --only-chunks 局部改景增量重渲 + -c copy 无损秒拼，改单幕减少 75% 渲染算力；
 *   4. 使用单次 CDP Page.captureScreenshot + SIGINT/SIGTERM/finally 强制回收 headless Chrome，杜绝残留僵尸进程。
 *
 * 用法:
 *   node render_p5_parallel.mjs --root <project-dir> --audio assets/clip.m4a --out out/final.mp4 \
 *     --fps 30 --frames 2160 [--workers auto] [--parallel-agents 1] [--scale 1.0] \
 *     [--only-chunks 2,3] [--encoder auto|videotoolbox|libx264] [--dry-run]
 */
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { execFileSync, spawn } from 'node:child_process';

const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'application/javascript; charset=utf-8',
  '.mjs': 'application/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.svg': 'image/svg+xml',
};

function parseArgs(argv) {
  const opts = {
    root: process.cwd(),
    entry: 'src/index.html',
    energy: '',
    audio: '',
    out: 'out/final.mp4',
    chunkDir: 'out_chunks',
    fps: 30,
    frames: 0,
    width: 1920,
    height: 1080,
    scale: 1.0,
    workers: 'auto',
    chunks: 0,
    onlyChunks: '',
    parallelAgents: 1,
    encoder: 'auto',
    quality: 92,
    crf: 18,
    hwBitrate: '12M',
    dryRun: false,
  };
  for (let i = 2; i < argv.length; i++) {
    const k = argv[i];
    const next = () => argv[++i];
    if (k === '--root') opts.root = path.resolve(next());
    else if (k === '--entry') opts.entry = next();
    else if (k === '--energy') opts.energy = path.resolve(next());
    else if (k === '--audio') opts.audio = path.resolve(next());
    else if (k === '--out') opts.out = path.resolve(next());
    else if (k === '--chunk-dir') opts.chunkDir = next();
    else if (k === '--fps') opts.fps = Number(next());
    else if (k === '--frames') opts.frames = Number(next());
    else if (k === '--width') opts.width = Number(next());
    else if (k === '--height') opts.height = Number(next());
    else if (k === '--scale') opts.scale = Number(next());
    else if (k === '--workers') opts.workers = next();
    else if (k === '--chunks') opts.chunks = Number(next());
    else if (k === '--only-chunks') opts.onlyChunks = next();
    else if (k === '--parallel-agents') opts.parallelAgents = Math.max(1, Number(next()) || 1);
    else if (k === '--encoder') opts.encoder = next();
    else if (k === '--quality') opts.quality = Number(next());
    else if (k === '--crf') opts.crf = Number(next());
    else if (k === '--hw-bitrate') opts.hwBitrate = next();
    else if (k === '--dry-run') opts.dryRun = true;
    else if (k === '-h' || k === '--help') {
      console.log('Usage: node render_p5_parallel.mjs --root <dir> --frames <N> [--fps 30] [--only-chunks 0,1] [--dry-run]');
      process.exit(0);
    }
  }
  return opts;
}

function detectEncoder(pref) {
  if (pref && pref !== 'auto') {
    if (pref === 'videotoolbox') return 'h264_videotoolbox';
    if (pref === 'nvenc') return 'h264_nvenc';
    return pref;
  }
  try {
    const out = execFileSync('ffmpeg', ['-hide_banner', '-encoders'], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] });
    if (process.platform === 'darwin' && out.includes(' h264_videotoolbox ')) return 'h264_videotoolbox';
    if (out.includes(' h264_nvenc ')) return 'h264_nvenc';
    if (out.includes(' h264_qsv ')) return 'h264_qsv';
  } catch {
    // ignore and fallback
  }
  return 'libx264';
}

function computeWorkers(workersArg, parallelAgents) {
  const cpus = Math.max(1, os.cpus().length);
  const ramGb = os.totalmem() / (1024 ** 3);
  if (workersArg !== 'auto' && Number(workersArg) > 0) {
    return { workers: Math.floor(Number(workersArg)), cpus, ramGb: Number(ramGb.toFixed(1)) };
  }
  // 每个 headless Chromium + FFmpeg 管线约 2.5GB 峰值内存，预留 4GB 给系统与宿主
  const ramCap = Math.max(1, Math.floor((Math.max(3, ramGb - 4) / 2.5) / parallelAgents));
  const cpuCap = Math.max(1, Math.floor((cpus * 0.5) / parallelAgents));
  const workers = Math.max(1, Math.min(4, ramCap, cpuCap));
  return { workers, cpus, ramGb: Number(ramGb.toFixed(1)) };
}

function buildChunkPlan(totalFrames, numChunks, onlyChunksStr) {
  const n = Math.max(1, numChunks);
  const base = Math.floor(totalFrames / n);
  const rem = totalFrames % n;
  const selected = onlyChunksStr
    ? new Set(onlyChunksStr.split(',').map((s) => Number(s.trim())).filter((v) => !Number.isNaN(v)))
    : null;
  const plan = [];
  let cursor = 0;
  for (let i = 0; i < n; i++) {
    const len = base + (i < rem ? 1 : 0);
    const start = cursor;
    const end = cursor + len;
    cursor = end;
    plan.push({
      id: i,
      startFrame: start,
      endFrame: end,
      render: selected ? selected.has(i) : true,
    });
  }
  return plan;
}

function encoderFlags(codec, threadsPerWorker, opts) {
  const gop = String(Math.max(15, Math.round(opts.fps)));
  if (codec === 'h264_videotoolbox') {
    return ['-c:v', 'h264_videotoolbox', '-b:v', opts.hwBitrate, '-g', gop, '-pix_fmt', 'yuv420p', '-profile:v', 'high'];
  }
  if (codec === 'h264_nvenc') {
    return ['-c:v', 'h264_nvenc', '-preset', 'p4', '-cq', String(opts.crf), '-g', gop, '-pix_fmt', 'yuv420p'];
  }
  return [
    '-c:v', 'libx264',
    '-preset', 'fast',
    '-crf', String(opts.crf),
    '-g', gop,
    '-threads', String(Math.max(1, threadsPerWorker)),
    '-pix_fmt', 'yuv420p',
  ];
}

function findBrowser() {
  const envPath = process.env.PUPPETEER_EXECUTABLE_PATH || process.env.CHROME_PATH;
  if (envPath && fs.existsSync(envPath)) return envPath;
  const candidates = process.platform === 'darwin'
    ? [
        '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
        '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',
        '/Applications/Chromium.app/Contents/MacOS/Chromium',
      ]
    : ['/usr/bin/google-chrome', '/usr/bin/chromium', '/usr/bin/chromium-browser', '/usr/bin/microsoft-edge'];
  for (const p of candidates) {
    if (fs.existsSync(p)) return p;
  }
  throw new Error('No Chromium/Edge/Chrome executable found. Set CHROME_PATH or PUPPETEER_EXECUTABLE_PATH.');
}

function startStaticServer(root, entry) {
  return new Promise((resolve) => {
    const server = http.createServer((req, res) => {
      const cleanPath = decodeURIComponent((req.url || '/').split('?')[0]).replace(/^\/+/, '');
      const fullPath = path.join(root, cleanPath);
      if (fullPath.startsWith(root) && fs.existsSync(fullPath) && fs.statSync(fullPath).isFile()) {
        res.writeHead(200, { 'Content-Type': MIME[path.extname(fullPath)] || 'application/octet-stream' });
        fs.createReadStream(fullPath).pipe(res);
      } else {
        res.writeHead(404);
        res.end('Not Found');
      }
    });
    server.listen(0, '127.0.0.1', () => {
      const { port } = server.address();
      resolve({ server, url: `http://127.0.0.1:${port}/${entry.replace(/^\/+/, '')}` });
    });
  });
}

function runCmd(cmd, args) {
  return new Promise((resolve, reject) => {
    const proc = spawn(cmd, args, { stdio: ['ignore', 'pipe', 'pipe'] });
    let err = '';
    proc.stderr.on('data', (d) => (err += d.toString()));
    proc.on('close', (code) => (code === 0 ? resolve() : reject(new Error(`${cmd} failed (${code}): ${err.slice(-400)}`))));
  });
}

async function renderChunk(browser, pageUrl, energy, chunk, chunkPath, codec, threadsPerWorker, opts) {
  const page = await browser.newPage();
  const cdp = await page.createCDPSession();
  try {
    await page.goto(pageUrl, { waitUntil: 'load' });
    await page.waitForFunction(() => window.__READY__ === true, { timeout: 25000 });
    if (energy) {
      await page.evaluate((e) => window.setEnergyData && window.setEnergyData(e), energy);
    }

    const ffArgs = [
      '-y', '-hide_banner', '-loglevel', 'error',
      '-f', 'image2pipe', '-vcodec', 'mjpeg', '-r', String(opts.fps), '-i', '-',
      '-video_track_timescale', String(Math.round(opts.fps * 1000)),
      ...encoderFlags(codec, threadsPerWorker, opts),
      chunkPath,
    ];
    const ff = spawn('ffmpeg', ffArgs, { stdio: ['pipe', 'ignore', 'pipe'] });
    let ffErr = '';
    ff.stderr.on('data', (d) => (ffErr += d.toString()));
    const ffDone = new Promise((resolve, reject) => {
      ff.on('close', (code) => (code === 0 ? resolve() : reject(new Error(`ffmpeg chunk ${chunk.id}: ${ffErr.slice(-300)}`))));
    });

    for (let f = chunk.startFrame; f < chunk.endFrame; f++) {
      await page.evaluate((idx) => window.renderFrame(idx), f);
      const { data } = await cdp.send('Page.captureScreenshot', { format: 'jpeg', quality: opts.quality });
      const buf = Buffer.from(data, 'base64');
      if (!ff.stdin.write(buf)) {
        await new Promise((r) => ff.stdin.once('drain', r));
      }
    }
    ff.stdin.end();
    await ffDone;
  } finally {
    await cdp.detach().catch(() => {});
    await page.close().catch(() => {});
  }
}

async function main() {
  const opts = parseArgs(process.argv);
  const energy = opts.energy && fs.existsSync(opts.energy) ? JSON.parse(fs.readFileSync(opts.energy, 'utf8')) : null;
  if (!opts.frames && energy?.totalFrames) opts.frames = Number(energy.totalFrames);
  if (!opts.fps && energy?.fps) opts.fps = Number(energy.fps);
  if (!opts.frames || opts.frames <= 0) {
    throw new Error('Must provide --frames <N> (or --energy with totalFrames)');
  }

  const codec = detectEncoder(opts.encoder);
  const { workers, cpus, ramGb } = computeWorkers(opts.workers, opts.parallelAgents);
  const numChunks = opts.chunks > 0 ? opts.chunks : workers;
  const threadsPerWorker = Math.max(1, Math.floor(cpus / Math.max(1, workers)));
  const viewW = Math.max(2, Math.round((opts.width * opts.scale) / 2) * 2);
  const viewH = Math.max(2, Math.round((opts.height * opts.scale) / 2) * 2);
  const plan = buildChunkPlan(opts.frames, numChunks, opts.onlyChunks);

  const summary = {
    encoder: codec,
    workers,
    threadsPerWorker,
    hostCpus: cpus,
    hostRamGb: ramGb,
    viewport: `${viewW}x${viewH}`,
    fps: opts.fps,
    totalFrames: opts.frames,
    chunks: plan,
  };

  if (opts.dryRun) {
    console.log(JSON.stringify(summary, null, 2));
    return;
  }

  const { default: puppeteer } = await import('puppeteer-core');
  const chunkDir = path.isAbsolute(opts.chunkDir) ? opts.chunkDir : path.join(opts.root, opts.chunkDir);
  fs.mkdirSync(chunkDir, { recursive: true });
  fs.mkdirSync(path.dirname(opts.out), { recursive: true });

  const { server, url } = await startStaticServer(opts.root, opts.entry);
  const browser = await puppeteer.launch({
    executablePath: findBrowser(),
    headless: 'new',
    args: ['--no-sandbox', '--disable-setuid-sandbox', '--disable-dev-shm-usage', `--window-size=${viewW},${viewH}`],
    defaultViewport: { width: viewW, height: viewH, deviceScaleFactor: 1 },
  });

  const cleanup = async () => {
    await browser.close().catch(() => {});
    server.close();
  };
  const onSignal = () => {
    cleanup().finally(() => process.exit(130));
  };
  process.once('SIGINT', onSignal);
  process.once('SIGTERM', onSignal);

  try {
    const toRender = plan.filter((c) => c.render);
    // 严格按 workers 上限并发，避免无界开页吃光内存
    const queue = [...toRender];
    const runners = Array.from({ length: Math.min(workers, queue.length) }, async () => {
      while (queue.length > 0) {
        const chunk = queue.shift();
        const chunkPath = path.join(chunkDir, `chunk_${String(chunk.id).padStart(2, '0')}.mp4`);
        await renderChunk(browser, url, energy, chunk, chunkPath, codec, threadsPerWorker, opts);
      }
    });
    await Promise.all(runners);

    const chunkPaths = plan.map((c) => path.join(chunkDir, `chunk_${String(c.id).padStart(2, '0')}.mp4`));
    for (const cp of chunkPaths) {
      if (!fs.existsSync(cp)) {
        throw new Error(`Missing chunk for concat: ${cp} (remove --only-chunks for first full render)`);
      }
    }
    const listPath = path.join(chunkDir, 'concat.txt');
    fs.writeFileSync(listPath, chunkPaths.map((p) => `file '${p.replace(/'/g, "'\\''")}'`).join('\n') + '\n');

    const mergeArgs = ['-y', '-hide_banner', '-loglevel', 'error', '-f', 'concat', '-safe', '0', '-i', listPath];
    if (opts.audio && fs.existsSync(opts.audio)) {
      mergeArgs.push('-i', opts.audio, '-map', '0:v:0', '-map', '1:a:0', '-c:v', 'copy', '-c:a', 'aac', '-b:a', '320k', '-ar', '48000', '-shortest');
    } else {
      mergeArgs.push('-c:v', 'copy');
    }
    mergeArgs.push('-movflags', '+faststart', opts.out);
    await runCmd('ffmpeg', mergeArgs);
    console.log(`Rendered -> ${opts.out} (${codec}, workers=${workers}, rerendered=${toRender.length}/${plan.length} chunks)`);
  } finally {
    await cleanup();
  }
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
