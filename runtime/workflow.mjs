#!/usr/bin/env node
// Run a Claude Code Workflow script from Codex with read-only Claude CLI workers (installed by Twins).
import { spawn, spawnSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import { readFile, writeFile, mkdir, readdir, rename } from 'node:fs/promises';
import { homedir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createHash, randomUUID } from 'node:crypto';

const options = {};
for (let i = 2; i < process.argv.length; i += 2) {
  if (!process.argv[i].startsWith('--') || process.argv[i + 1] === undefined) {
    throw new Error('Use --script PATH --args TEXT --output PATH [--resume-from RUN_DIR] [--max-parallel N]');
  }
  options[process.argv[i].slice(2)] = process.argv[i + 1];
}
if (!options.script) throw new Error('--script is required');
const script = path.resolve(options.script);
const run = path.resolve(options.output || path.join(homedir(), '.codex', 'twins', 'workflows', randomUUID(), 'result.json'));
const directory = path.dirname(run);
const previous = options['resume-from'] && path.resolve(options['resume-from']);
const reservedName = name => name === 'attempt.json' || name === 'run.json' || /^\d+\.json$/.test(name);
if (reservedName(path.basename(run))) throw new Error('Use an output filename such as result.json');
const maximum = Number(options['max-parallel'] || 4);
if (!Number.isInteger(maximum) || maximum < 1 || maximum > 8) throw new Error('max-parallel must be 1..8');
const cacheTTL = process.env.CLAUDE_CODE_PROMPT_CACHE_TTL || '5m';
const [, cacheAmount, cacheUnit] = /^(\d+)([mh])$/.exec(cacheTTL) ?? [cacheTTL, 5, 'm'];
const cacheLifetime = cacheAmount * (cacheUnit === 'h' ? 60 : 1) * 60 * 1000;
// Claude refuses --strict-mcp-config when the administrator has set the MCP servers.
const managedServers = options['managed-mcp'] ? [options['managed-mcp']]
  : ['/Library/Application Support/ClaudeCode/managed-mcp.json', '/etc/claude-code/managed-mcp.json'];
const mcpFlags = managedServers.some(file => existsSync(file)) ? [] : ['--strict-mcp-config'];
await mkdir(directory, { recursive: true });
const source = await readFile(script, 'utf8');
const bridge = path.join(path.dirname(fileURLToPath(import.meta.url)), 'bridge.py');
const policy = spawnSync(options.python || 'python3', [bridge, 'PreToolUse'], {
  input: JSON.stringify({ hook_event_name: 'PreToolUse', tool_name: 'Workflow',
    tool_input: { scriptPath: script, args: options.args || '' }, cwd: process.cwd(),
    session_id: process.env.CODEX_THREAD_ID || 'workflow-' + randomUUID() }), encoding: 'utf8',
  timeout: 30000,
});
if (policy.error || policy.status !== 0) throw new Error('Workflow checks failed: ' + (policy.error || policy.stderr));
if (policy.stdout.trim()) {
  const verdict = JSON.parse(policy.stdout);
  const specific = verdict.hookSpecificOutput || {};
  if (specific.permissionDecision === 'deny' || verdict.decision === 'block') {
    throw new Error(specific.permissionDecisionReason || verdict.reason);
  }
}

function hash(value) {
  return createHash('sha256').update(value).digest('hex');
}
function git(...args) {
  const result = spawnSync('git', args, { encoding: 'utf8', maxBuffer: 8 * 1024 * 1024 });
  return result.status === 0 ? result.stdout : null;
}
async function reviewIdentity() {
  const root = git('rev-parse', '--show-toplevel')?.trim();
  if (!root || directory === root || directory.startsWith(root + path.sep)) return null;
  const status = git('status', '--porcelain', '--untracked-files=all', '--ignore-submodules=none');
  if (status !== '') return null;
  const head = git('rev-parse', '--verify', 'HEAD');
  const refs = git('for-each-ref', '--format=%(refname) %(objectname)');
  if (!head || refs === null) return null;
  const claudeDir = path.join(homedir(), '.claude');
  const rulesDir = path.join(claudeDir, 'rules');
  const rules = await readdir(rulesDir, { recursive: true, withFileTypes: true })
    .catch(error => { if (error.code === 'ENOENT') return []; throw error; });
  const instructionFiles = [
    path.join(claudeDir, 'CLAUDE.md'),
    path.join(process.cwd(), 'CLAUDE.md'),
    path.join(process.cwd(), 'CLAUDE.local.md'),
    ...rules.filter(rule => rule.name.endsWith('.md') && !rule.isDirectory())
      .map(rule => path.join(rule.parentPath ?? rule.path, rule.name)).sort(),
  ];
  const instructions = await Promise.all(instructionFiles.map(async file => {
    const body = await readFile(file).catch(error => {
      if (error.code === 'ENOENT') return null;
      throw error;
    });
    return [file, body === null ? null : hash(body)];
  }));
  return hash(JSON.stringify({
    cwd: process.cwd(), script, source, args: options.args || '',
    runner: hash(await readFile(fileURLToPath(import.meta.url))), head, refs, instructions,
    branch: git('symbolic-ref', '-q', 'HEAD'),
    upstream: git('rev-parse', '--symbolic-full-name', '@{upstream}'),
    claude: options.claude || 'claude',
  }));
}
async function readJSON(file) {
  const raw = await readFile(file, 'utf8').catch(error => {
    if (error.code === 'ENOENT') return null;
    throw error;
  });
  return raw === null ? null : JSON.parse(raw);
}
const WARMUP = 'Your task arrives in the next message. If a result schema is required now, '
  + 'fill it with empty values and do nothing else.';
const MAX_ANSWER = 20 * 1024 * 1024;
const MAX_LINE = 200 * 1024 * 1024;
function parseEvent(line) {
  try { return JSON.parse(line); } catch { return null; }
}
function structuredResult(response, hasSchema) {
  if (response.is_error) throw new Error(JSON.stringify(response));
  if (!hasSchema) return response.result;
  const data = response.structured_output || JSON.parse(response.result);
  if (!data || typeof data !== 'object') throw new Error('Missing structured result');
  return data;
}
async function writeJSON(file, value) {
  const temporary = file + '.' + randomUUID() + '.tmp';
  await writeFile(temporary, JSON.stringify(value, null, 2) + '\n', { flag: 'wx' });
  await rename(temporary, file);
}

const identity = await reviewIdentity();
let checkpointValid = Boolean(identity);
if (previous) {
  const checkpoint = await readJSON(path.join(previous, 'attempt.json'));
  if (!identity || checkpoint?.identity !== identity) {
    throw new Error('Cannot resume: review inputs changed, the worktree is dirty, or the previous run has no checkpoint');
  }
  const previousRun = await readJSON(path.join(previous, 'run.json'));
  if (previousRun?.complete) throw new Error('Cannot resume a completed workflow');
  if (previousRun?.checkpointValid === false) throw new Error('Cannot resume: review inputs changed during the previous workflow');
  if (!previousRun) {
    try {
      process.kill(checkpoint.pid, 0);
      throw new Error('Cannot resume while the previous workflow is running');
    } catch (error) {
      if (error.code !== 'ESRCH') throw error;
    }
  }
}
if ((await readdir(directory)).some(name => name === path.basename(run) || reservedName(name))) {
  throw new Error('Use a new output directory for each workflow attempt');
}
await writeFile(path.join(directory, 'attempt.json'), JSON.stringify({ identity, pid: process.pid }), { flag: 'wx' });

const children = new Set();
const warming = new Set();
const lastUsed = new Map();
const pending = [];
const waiting = [];
let running = 0;
let serial = 0;
let stopped = false;
const trace = [];
function wakeAll() {
  for (const wake of waiting.splice(0)) wake();
}
function stop() {
  stopped = true;
  wakeAll();
  for (const child of children) {
    try { process.kill(-child.pid, 'SIGTERM'); } catch {}
    setTimeout(() => { try { process.kill(-child.pid, 'SIGKILL'); } catch {} }, 3000).unref();
  }
}
for (const signal of ['SIGINT', 'SIGTERM']) process.on(signal, stop);
const totalTimeout = setTimeout(stop, 60 * 60 * 1000);
function phase(name) { process.stderr.write('Phase: ' + name + '\n'); }
function log(message) { process.stderr.write(String(message) + '\n'); }
function agent(prompt, config = {}) {
  const number = ++serial;
  const task = runAgent(number, prompt, config);
  pending.push(task);
  return task;
}
// Workers with the same arguments share the cached prefix, but only after one of them has written it: the
// first goes ahead, the others wait for the end of its warm-up turn. They hold no place while they wait.
async function takePlace(key) {
  while (!stopped && (running >= maximum || warming.has(key))) await new Promise(resolve => waiting.push(resolve));
  if (stopped) throw new Error('Workflow stopped');
  running++;
  if (Date.now() - (lastUsed.get(key) ?? -Infinity) < cacheLifetime) return () => {};
  warming.add(key);
  let released = false;
  return () => {
    if (released) return;
    released = true;
    warming.delete(key);
    wakeAll();
  };
}
function runWorker(label, args, prompt, endWarmup) {
  return new Promise((resolve, reject) => {
    const child = spawn(options.claude || 'claude', args, { detached: true,
      env: { ...process.env, CLAUDE_CODE_PROMPT_CACHE_TTL: cacheTTL }, stdio: ['pipe', 'pipe', 'pipe'] });
    children.add(child);
    let rest = '', stderr = '', warmup = null, answer = null, last = null;
    const fail = message => {
      try { process.kill(-child.pid, 'SIGKILL'); } catch {}
      reject(new Error(message));
    };
    const timer = setTimeout(() => fail('Worker timed out: ' + label), 10 * 60 * 1000);
    const send = text => child.stdin.write(JSON.stringify({ type: 'user', message: { role: 'user', content: text } }) + '\n');
    const readLine = line => {
      const event = parseEvent(line);
      // A message of another session gives a result too; it is not an answer to the task.
      if (event?.type !== 'result' || event.origin?.kind === 'peer') return;
      if (line.length > MAX_ANSWER) { fail('Worker output exceeded limit: ' + label); return; }
      if (warmup) {
        // After a background command ends, Claude goes on and answers again: the last answer counts,
        // but a short remark must not replace one that fills the schema.
        if (event.structured_output || !answer?.structured_output) answer = event;
        last = event;
        return;
      }
      // No turns: a hook refused the message and nothing went to the model.
      if (event.is_error || event.num_turns === 0) { fail(label + ': warm-up failed: ' + line); return; }
      warmup = event;
      endWarmup();
      // Not earlier: Claude can join messages that wait together into one turn with one result.
      send(prompt);
      child.stdin.end();
    };
    child.stdout.setEncoding('utf8');
    child.stdout.on('data', data => {
      const lines = data.split('\n');
      lines[0] = rest + lines[0];
      rest = lines.pop();
      lines.forEach(readLine);
      if (rest.length > MAX_LINE) fail('Worker output exceeded limit: ' + label);
    });
    child.stderr.on('data', data => { stderr = (stderr + data).slice(-16000); });
    child.on('error', error => { clearTimeout(timer); children.delete(child); reject(error); });
    child.on('close', code => {
      clearTimeout(timer); children.delete(child);
      if (code !== 0) { reject(new Error(label + ': exit ' + code + '\n' + stderr)); return; }
      if (rest) readLine(rest);
      if (!answer) { reject(new Error(label + ': invalid result: no answer to the task')); return; }
      // The costs are sums of the whole process, so the last result has them all.
      resolve({ ...answer, total_cost_usd: last.total_cost_usd, modelUsage: last.modelUsage, warmup_usage: warmup.usage });
    });
    child.stdin.on('error', () => {});
    send(WARMUP);
  });
}
async function runAgent(number, prompt, config) {
  const label = config.label || 'worker-' + number;
  const entry = { number, label, model: config.model || 'Claude user default' };
  trace.push(entry);
  // Two user messages: a fixed one, then the task. The prompt cache reuses only a prefix that ends on a
  // whole message, and the first message also carries the user's rules. With the task inside it, every
  // worker writes those rules to the cache again (measured: $0.248 against $0.029 for a second worker).
  const args = ['-p', '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose',
    '--permission-mode', 'plan',
    '--permission-prompts', 'none', '--no-session-persistence', ...mcpFlags, '--tools', 'Read,Glob,Grep,Bash',
    '--append-system-prompt', 'You are a read-only leaf worker in the user\'s workflow. Do not delegate, start another workflow, edit files, commit, push, or message anyone. Read sources independently and return the requested schema.'];
  if (config.model) args.push('--model', config.model);
  if (config.effort) args.push('--effort', config.effort);
  if (config.schema) args.push('--json-schema', JSON.stringify(config.schema));
  const filename = String(number).padStart(3, '0') + '.json';
  const request = hash(JSON.stringify({ args, label, phase: config.phase, prompt }));
  const key = hash(JSON.stringify(args));
  let endWarmup = null;
  try {
    const saved = previous && await readJSON(path.join(previous, filename)).catch(error => {
      if (error instanceof SyntaxError) return null;
      throw error;
    });
    if (saved?.workflow_request === request) {
      const data = structuredResult(saved, Boolean(config.schema));
      await writeJSON(path.join(directory, filename), saved);
      entry.reused = true;
      entry.finished = new Date().toISOString();
      log('Reused: ' + label);
      return data;
    }
    endWarmup = await takePlace(key);
    if (stopped) throw new Error('Workflow stopped');
    entry.started = new Date().toISOString();
    log('Started: ' + label);
    const response = await runWorker(label, args, prompt, () => { lastUsed.set(key, Date.now()); endWarmup(); });
    let data;
    try {
      data = structuredResult(response, Boolean(config.schema));
    } catch (error) { throw new Error(label + ': invalid result: ' + error.message); }
    await writeJSON(path.join(directory, filename), { ...response, workflow_request: request });
    entry.finished = new Date().toISOString();
    log('Finished: ' + label);
    return data;
  } catch (error) {
    entry.error = error.message;
    stop();
    throw error;
  } finally {
    if (endWarmup) {
      running--;
      endWarmup();
      wakeAll();
    }
  }
}
async function parallel(functions) { return Promise.all(functions.map(fn => fn())); }
try {
  const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
  // The local workflow is trusted code; no source rewriting beyond its meta export.
  const execute = new AsyncFunction('agent', 'parallel', 'phase', 'log', 'args',
    source.replace(/\bexport\s+const\s+meta\s*=/, 'const meta ='));
  const result = await execute(agent, parallel, phase, log, options.args || '');
  if (stopped || result?.error) throw new Error(result?.error || 'Workflow stopped');
  if (identity && identity !== await reviewIdentity()) {
    checkpointValid = false;
    if (previous) throw new Error('Review inputs changed during the resumed workflow');
  }
  if (stopped) throw new Error('Workflow stopped');
  await writeJSON(run, result);
  process.stdout.write(run + '\n');
} catch (error) {
  stop();
  process.stderr.write(error.message + '\n');
  process.exitCode = 1;
} finally {
  clearTimeout(totalTimeout);
  await Promise.allSettled(pending);
  if (stopped && checkpointValid) checkpointValid = identity === await reviewIdentity().catch(() => null);
  await writeJSON(path.join(directory, 'run.json'), { script, args: options.args || '', trace, complete: !stopped, checkpointValid });
}
