#!/usr/bin/env node
/**
 * 高能效 Puppeteer + p5.js 2.5D 立体绘本并发渲染器（路线 B 标准参考脚本）。
 *
 * 核心特性与安全护栏：
 *   1. 分片数（--chunks，默认固定 4）与并发数（--workers）彻底解耦，变更并发数不会移动分片边界；
 *   2. 每片原子落盘并写入 chunk_XX.meta.json（记录帧区间、帧率、分辨率、编码器、GOP、timescale），
 *      局部重渲复用旧片前强制校验元数据完全一致，杜绝漏帧/错拼；
 *   3. 硬件编码 1 帧实测探活（macOS VideoToolbox / NVENC / QSV），初始化失败整批统一回退 libx264（限 -threads）；
 *   4. 严格校验 --only-chunks 范围与显式 --audio 文件存在性（相对路径优先相对 --root 解析）；
 *   5. 使用 CDP Page.captureScreenshot + SIGINT/SIGTERM/finally 强制关闭 headless Chrome。
 *
 * 用法:
 *   node render_p5_parallel.mjs --root <project-dir> --audio assets/clip.m4a --out out/final.mp4 \
 *     --fps 30 --frames 2160 [--chunks 4] [--workers auto] [--parallel-agents 1] [--scale 1.0] \
 *     [--only-chunks 2,3] [--encoder auto|videotoolbox|libx264] [--dry-run]
 */
import fs from 'node:fs';
import http from 'node:http';
import { createRequire } from 'node:module';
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
    chunks: 4, // 固定默认分片数，与 workers / parallel-agents 彻底解耦
    onlyChunks: '',
    parallelAgents: 1,
    encoder: 'auto',
    audioSync: 'pad', // pad（默认补静音保留完整帧数）| error（短音频报错）| shortest（显式按短轨截断）
    noSandbox: false, // 默认保留浏览器沙箱，仅在 root 容器等受限环境显式传 --no-sandbox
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
    else if (k === '--energy') opts.energy = next();
    else if (k === '--audio') opts.audio = next();
    else if (k === '--out') opts.out = next();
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
    else if (k === '--audio-sync') opts.audioSync = next();
    else if (k === '--no-sandbox') opts.noSandbox = true;
    else if (k === '--quality') opts.quality = Number(next());
    else if (k === '--crf') opts.crf = Number(next());
    else if (k === '--hw-bitrate') opts.hwBitrate = next();
    else if (k === '--dry-run') opts.dryRun = true;
    else if (k === '-h' || k === '--help') {
      console.log('Usage: node render_p5_parallel.mjs --root <dir> --frames <N> [--fps 30] [--chunks 4] [--audio-sync pad|error|shortest] [--dry-run]');
      process.exit(0);
    }
  }
  if (!['pad', 'error', 'shortest'].includes(opts.audioSync)) {
    throw new Error(`无效 --audio-sync 参数: ${opts.audioSync}（仅支持 pad | error | shortest）`);
  }
  return opts;
}

function resolveProjectPath(rawPath, root, mustExistLabel = '') {
  if (!rawPath) return '';
  if (path.isAbsolute(rawPath)) {
    if (mustExistLabel && !fs.existsSync(rawPath)) {
      throw new Error(`指定的${mustExistLabel}不存在: ${rawPath}`);
    }
    return rawPath;
  }
  const fromRoot = path.resolve(root, rawPath);
  if (fs.existsSync(fromRoot)) return fromRoot;
  const fromCwd = path.resolve(process.cwd(), rawPath);
  if (fs.existsSync(fromCwd)) return fromCwd;
  if (mustExistLabel) {
    throw new Error(`指定的${mustExistLabel}不存在（已检查 --root 下 ${fromRoot} 与当前目录 ${fromCwd}）`);
  }
  return fromRoot;
}

function probeEncoderUsable(codec) {
  try {
    execFileSync(
      'ffmpeg',
      [
        '-y', '-hide_banner', '-loglevel', 'error',
        '-f', 'lavfi', '-i', 'color=c=black:s=64x64:d=0.05:r=24',
        '-frames:v', '1',
        '-c:v', codec, '-pix_fmt', 'yuv420p',
        '-f', 'null', '-',
      ],
      { stdio: ['ignore', 'ignore', 'ignore'] },
    );
    return true;
  } catch {
    return false;
  }
}

function detectEncoder(pref) {
  if (pref && pref !== 'auto') {
    const mapped = pref === 'videotoolbox' ? 'h264_videotoolbox' : (pref === 'nvenc' ? 'h264_nvenc' : pref);
    if (mapped !== 'libx264' && !probeEncoderUsable(mapped)) {
      throw new Error(`显式请求的编码器 ${mapped} 在当前环境不可用或初始化失败`);
    }
    return mapped;
  }
  try {
    const out = execFileSync('ffmpeg', ['-hide_banner', '-encoders'], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] });
    const candidates = [];
    if (process.platform === 'darwin' && out.includes(' h264_videotoolbox ')) candidates.push('h264_videotoolbox');
    for (const c of ['h264_nvenc', 'h264_qsv', 'h264_vaapi']) {
      if (out.includes(` ${c} `) && !candidates.includes(c)) candidates.push(c);
    }
    for (const c of candidates) {
      if (probeEncoderUsable(c)) return c;
    }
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
  const ramCap = Math.max(1, Math.floor((Math.max(3, ramGb - 4) / 2.5) / parallelAgents));
  const cpuCap = Math.max(1, Math.floor((cpus * 0.5) / parallelAgents));
  const workers = Math.max(1, Math.min(4, ramCap, cpuCap));
  return { workers, cpus, ramGb: Number(ramGb.toFixed(1)) };
}

function buildChunkPlan(totalFrames, numChunks, onlyChunksStr) {
  if (!Number.isInteger(numChunks) || numChunks < 1) {
    throw new Error(`无效 --chunks 参数: ${numChunks}（必须为正整数）`);
  }
  const n = Math.min(numChunks, totalFrames);
  let selected = null;
  if (onlyChunksStr !== '') {
    const tokens = onlyChunksStr.split(',').map((s) => s.trim()).filter(Boolean);
    if (tokens.length === 0) {
      throw new Error('--only-chunks 不能为空列表');
    }
    selected = new Set();
    for (const tok of tokens) {
      if (!/^\d+$/.test(tok)) {
        throw new Error(`无效分片编号 '${tok}'（必须为 0..${n - 1} 的整数）`);
      }
      const id = Number(tok);
      if (id < 0 || id >= n) {
        throw new Error(`--only-chunks 中的分片编号 ${id} 越界（有效范围 0..${n - 1}，当前 --chunks=${n}）`);
      }
      selected.add(id);
    }
  }

  const base = Math.floor(totalFrames / n);
  const rem = totalFrames % n;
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

function chunkMetaExpected(chunk, spec) {
  return {
    id: chunk.id,
    startFrame: chunk.startFrame,
    endFrame: chunk.endFrame,
    fps: spec.fps,
    width: spec.width,
    height: spec.height,
    encoder: spec.encoder,
    gop: spec.gop,
    timescale: spec.timescale,
  };
}

function verifyChunkSidecar(chunkPath, metaPath, expected) {
  if (!fs.existsSync(chunkPath)) {
    throw new Error(`缺少待复用的分片视频: ${chunkPath}（首次渲染请勿传 --only-chunks）`);
  }
  if (!fs.existsSync(metaPath)) {
    throw new Error(`分片 ${expected.id} 缺少元数据文件 ${metaPath}，无法验证帧区间与编码参数，请重新渲染该分片`);
  }
  let actual;
  try {
    actual = JSON.parse(fs.readFileSync(metaPath, 'utf8'));
  } catch (err) {
    throw new Error(`分片 ${expected.id} 元数据损坏 (${metaPath}): ${err.message}`);
  }
  const diffs = [];
  for (const k of Object.keys(expected)) {
    if (actual[k] !== expected[k]) {
      diffs.push(`${k}: 已有=${actual[k]} vs 当前=${expected[k]}`);
    }
  }
  if (diffs.length > 0) {
    throw new Error(
      `拒绝复用分片 ${expected.id}（${chunkPath}），参数不匹配: ${diffs.join('; ')}。请全量重渲或包含该分片。`,
    );
  }
}

function encoderFlags(codec, threadsPerWorker, opts, gop) {
  if (codec === 'h264_videotoolbox') {
    return ['-c:v', 'h264_videotoolbox', '-b:v', opts.hwBitrate, '-g', String(gop), '-pix_fmt', 'yuv420p', '-profile:v', 'high'];
  }
  if (codec === 'h264_nvenc') {
    return ['-c:v', 'h264_nvenc', '-preset', 'p4', '-cq', String(opts.crf), '-g', String(gop), '-pix_fmt', 'yuv420p'];
  }
  return [
    '-c:v', 'libx264',
    '-preset', 'fast',
    '-crf', String(opts.crf),
    '-g', String(gop),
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

async function loadPuppeteer(root) {
  try {
    const mod = await import('puppeteer-core');
    return mod.default || mod;
  } catch {
    const req = createRequire(path.join(root, 'package.json'));
    const mod = req('puppeteer-core');
    return mod.default || mod;
  }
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

function parseFraction(frac) {
  if (!frac || frac === '0/0' || frac === 'N/A') return 0;
  if (String(frac).includes('/')) {
    const [num, den] = String(frac).split('/');
    const d = Number(den);
    return d > 0 ? Number(num) / d : 0;
  }
  return Number(frac) || 0;
}

function probeAudioDuration(audioPath) {
  const raw = execFileSync(
    'ffprobe',
    [
      '-v', 'error', '-select_streams', 'a:0',
      '-show_entries', 'stream=codec_type,duration,duration_ts,time_base',
      '-of', 'json', audioPath,
    ],
    { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'] },
  );
  const info = JSON.parse(raw);
  const streams = info.streams || [];
  if (streams.length === 0) {
    throw new Error(`指定的音频文件缺少有效音轨 a:0: ${audioPath}`);
  }
  const a0 = streams[0];
  let dur = Number(a0.duration);
  if (!Number.isFinite(dur) || dur <= 0) {
    const tb = parseFraction(a0.time_base);
    const dts = Number(a0.duration_ts);
    if (tb > 0 && Number.isFinite(dts) && dts > 0) {
      dur = dts * tb;
    }
  }
  if (!Number.isFinite(dur) || dur <= 0) {
    // 若流头无 duration（如部分无头封装），逐包读取 a:0 实际音频时长，绝不盲用可能含更长视频轨的容器总时长
    const pktRaw = execFileSync(
      'ffprobe',
      ['-v', 'error', '-select_streams', 'a:0', '-show_entries', 'packet=pts_time,duration_time', '-of', 'json', audioPath],
      { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'] },
    );
    const pkts = JSON.parse(pktRaw).packets || [];
    let maxEnd = 0;
    let sumDur = 0;
    for (const p of pkts) {
      const pt = Number(p.pts_time);
      const dt = Number(p.duration_time);
      if (Number.isFinite(dt) && dt > 0) sumDur += dt;
      if (Number.isFinite(pt) && Number.isFinite(dt) && pt + dt > maxEnd) maxEnd = pt + dt;
    }
    dur = maxEnd > 0 ? maxEnd : sumDur;
  }
  if (!Number.isFinite(dur) || dur <= 0) {
    throw new Error(`无法确认音轨 a:0 实际时长: ${audioPath}`);
  }
  return dur;
}

function probeVideoFrames(videoPath) {
  const out = execFileSync(
    'ffprobe',
    [
      '-v', 'error', '-count_frames', '-select_streams', 'v:0',
      '-show_entries', 'stream=nb_read_frames', '-of', 'csv=p=0', videoPath,
    ],
    { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'] },
  ).trim();
  return Number(out);
}

function runCmd(cmd, args) {
  return new Promise((resolve, reject) => {
    const proc = spawn(cmd, args, { stdio: ['ignore', 'pipe', 'pipe'] });
    let err = '';
    proc.stderr.on('data', (d) => (err += d.toString()));
    proc.on('close', (code) => (code === 0 ? resolve() : reject(new Error(`${cmd} failed (${code}): ${err.slice(-400)}`))));
  });
}

async function renderChunk(browser, pageUrl, energy, chunk, chunkPath, metaPath, spec, threadsPerWorker, opts) {
  const page = await browser.newPage();
  const cdp = await page.createCDPSession();
  const tmpChunkPath = `${chunkPath}.tmp.${process.pid}.mp4`;
  const tmpMetaPath = `${metaPath}.tmp.${process.pid}.json`;
  try {
    await page.goto(pageUrl, { waitUntil: 'load' });
    await page.waitForFunction(() => window.__READY__ === true, { timeout: 25000 });
    if (energy) {
      await page.evaluate((e) => window.setEnergyData && window.setEnergyData(e), energy);
    }

    const ffArgs = [
      '-y', '-hide_banner', '-loglevel', 'error',
      '-f', 'image2pipe', '-vcodec', 'mjpeg', '-r', String(spec.fps), '-i', '-',
      '-video_track_timescale', String(spec.timescale),
      ...encoderFlags(spec.encoder, threadsPerWorker, opts, spec.gop),
      tmpChunkPath,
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

    fs.renameSync(tmpChunkPath, chunkPath);
    fs.writeFileSync(tmpMetaPath, JSON.stringify(chunkMetaExpected(chunk, spec), null, 2) + '\n');
    fs.renameSync(tmpMetaPath, metaPath);
  } catch (err) {
    if (fs.existsSync(tmpChunkPath)) fs.unlinkSync(tmpChunkPath);
    if (fs.existsSync(tmpMetaPath)) fs.unlinkSync(tmpMetaPath);
    throw err;
  } finally {
    await cdp.detach().catch(() => {});
    await page.close().catch(() => {});
  }
}

async function main() {
  const opts = parseArgs(process.argv);
  const energyPath = opts.energy ? resolveProjectPath(opts.energy, opts.root, '能量数据文件(--energy)') : '';
  const audioPath = opts.audio ? resolveProjectPath(opts.audio, opts.root, '音频文件(--audio)') : '';
  const outPath = path.isAbsolute(opts.out) ? opts.out : path.resolve(opts.root, opts.out);
  const chunkDir = path.isAbsolute(opts.chunkDir) ? opts.chunkDir : path.resolve(opts.root, opts.chunkDir);

  const energy = energyPath ? JSON.parse(fs.readFileSync(energyPath, 'utf8')) : null;
  if (!opts.frames && energy?.totalFrames) opts.frames = Number(energy.totalFrames);
  if (!opts.fps && energy?.fps) opts.fps = Number(energy.fps);
  if (!opts.frames || opts.frames <= 0) {
    throw new Error('Must provide --frames <N> (or --energy with totalFrames)');
  }

  const codec = detectEncoder(opts.encoder);
  const { workers, cpus, ramGb } = computeWorkers(opts.workers, opts.parallelAgents);
  const threadsPerWorker = Math.max(1, Math.floor(cpus / Math.max(1, workers)));
  const viewW = Math.max(2, Math.round((opts.width * opts.scale) / 2) * 2);
  const viewH = Math.max(2, Math.round((opts.height * opts.scale) / 2) * 2);
  const gop = Math.max(15, Math.round(opts.fps));
  const timescale = Math.round(opts.fps * 1000);
  const plan = buildChunkPlan(opts.frames, opts.chunks, opts.onlyChunks);

  const spec = {
    encoder: codec,
    fps: opts.fps,
    width: viewW,
    height: viewH,
    gop,
    timescale,
  };

  const targetDurSec = opts.frames / opts.fps;
  if (audioPath && opts.audioSync === 'error') {
    const aDur = probeAudioDuration(audioPath);
    if (aDur < targetDurSec - 0.05) {
      throw new Error(
        `音频时长 (${aDur.toFixed(3)}s) 短于目标视频时长 (${targetDurSec.toFixed(3)}s = ${opts.frames}帧 @ ${opts.fps}fps)。` +
        '请改用 --audio-sync pad（尾部补静音保留完整画面）或 --audio-sync shortest（显式按短轨截断）。',
      );
    }
  }

  const browserArgs = ['--disable-dev-shm-usage', `--window-size=${viewW},${viewH}`];
  if (opts.noSandbox) {
    browserArgs.unshift('--no-sandbox', '--disable-setuid-sandbox');
  }

  const summary = {
    encoder: codec,
    workers,
    chunksCount: plan.length,
    threadsPerWorker,
    hostCpus: cpus,
    hostRamGb: ramGb,
    viewport: `${viewW}x${viewH}`,
    fps: opts.fps,
    totalFrames: opts.frames,
    audio: audioPath || null,
    audioSync: opts.audioSync,
    sandboxEnabled: !opts.noSandbox,
    browserArgs,
    chunks: plan,
  };

  if (opts.dryRun) {
    console.log(JSON.stringify(summary, null, 2));
    return;
  }

  // 在启动浏览器前先校验所有拟复用的分片元数据，快速失败不浪费渲染算力
  const reused = plan.filter((c) => !c.render);
  for (const c of reused) {
    const tag = String(c.id).padStart(2, '0');
    verifyChunkSidecar(
      path.join(chunkDir, `chunk_${tag}.mp4`),
      path.join(chunkDir, `chunk_${tag}.meta.json`),
      chunkMetaExpected(c, spec),
    );
  }

  const puppeteer = await loadPuppeteer(opts.root);
  fs.mkdirSync(chunkDir, { recursive: true });
  fs.mkdirSync(path.dirname(outPath), { recursive: true });

  const { server, url } = await startStaticServer(opts.root, opts.entry);
  const browser = await puppeteer.launch({
    executablePath: findBrowser(),
    headless: 'new',
    args: browserArgs,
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
    const queue = [...toRender];
    const runners = Array.from({ length: Math.min(workers, queue.length) }, async () => {
      while (queue.length > 0) {
        const chunk = queue.shift();
        const tag = String(chunk.id).padStart(2, '0');
        const chunkPath = path.join(chunkDir, `chunk_${tag}.mp4`);
        const metaPath = path.join(chunkDir, `chunk_${tag}.meta.json`);
        await renderChunk(browser, url, energy, chunk, chunkPath, metaPath, spec, threadsPerWorker, opts);
      }
    });
    await Promise.all(runners);

    const chunkPaths = [];
    for (const c of plan) {
      const tag = String(c.id).padStart(2, '0');
      const cp = path.join(chunkDir, `chunk_${tag}.mp4`);
      const mp = path.join(chunkDir, `chunk_${tag}.meta.json`);
      verifyChunkSidecar(cp, mp, chunkMetaExpected(c, spec));
      chunkPaths.push(cp);
    }

    const listPath = path.join(chunkDir, 'concat.txt');
    fs.writeFileSync(listPath, chunkPaths.map((p) => `file '${p.replace(/'/g, "'\\''")}'`).join('\n') + '\n');

    const tmpOut = `${outPath}.tmp.${process.pid}.mp4`;
    const mergeArgs = ['-y', '-hide_banner', '-loglevel', 'error', '-f', 'concat', '-safe', '0', '-i', listPath];
    if (audioPath) {
      if (opts.audioSync === 'shortest') {
        mergeArgs.push('-i', audioPath, '-map', '0:v:0', '-map', '1:a:0', '-c:v', 'copy', '-c:a', 'aac', '-b:a', '320k', '-ar', '48000', '-shortest');
      } else {
        // pad / error 均以完整视频帧数为准：音频不足补尾静音并精确截齐到视频总时长，绝不截掉画面帧
        mergeArgs.push(
          '-i', audioPath,
          '-map', '0:v:0', '-map', '1:a:0',
          '-c:v', 'copy',
          '-af', 'apad',
          '-c:a', 'aac', '-b:a', '320k', '-ar', '48000',
          '-t', targetDurSec.toFixed(6),
        );
      }
    } else {
      mergeArgs.push('-c:v', 'copy');
    }
    mergeArgs.push('-movflags', '+faststart', tmpOut);
    try {
      await runCmd('ffmpeg', mergeArgs);
      const actualFrames = probeVideoFrames(tmpOut);
      if (opts.audioSync !== 'shortest' && actualFrames !== opts.frames) {
        throw new Error(`发布前帧数校验失败：期望 ${opts.frames} 帧，实际输出 ${actualFrames} 帧`);
      }
      fs.renameSync(tmpOut, outPath);
      console.log(
        `Rendered -> ${outPath} (${codec}, frames=${actualFrames}/${opts.frames}, audioSync=${opts.audioSync}, workers=${workers}, chunks=${plan.length}, rerendered=${toRender.length}/${plan.length})`,
      );
    } catch (err) {
      if (fs.existsSync(tmpOut)) fs.unlinkSync(tmpOut);
      throw err;
    }
  } finally {
    await cleanup();
  }
}

main().catch((err) => {
  console.error(err.message || err);
  process.exit(1);
});
