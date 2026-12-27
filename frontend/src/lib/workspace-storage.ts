import { validStoredTurn, type DisplayTurn, type StoredTurn } from './workspace-stream';

export const SESSION_KEY = 'pkb.workspace.sessions.v1';
const READ_LIMIT = 2_000_000, WRITE_LIMIT = 750_000;
const MAX_TOMBSTONES = 200;

export interface WorkspaceSession {
    id: string;
    created_at: number;
    updated_at: number;
    revision: number;
    envelope_rev: number;
    turns: DisplayTurn[];
}
interface Envelope {
    envelope_rev: number;
    cleared_at: number;
    last_writer: string;
    tombstones: string[];
    sessions: WorkspaceSession[];
}
const empty = (): Envelope => ({ envelope_rev: 0, cleared_at: 0, last_writer: '', tombstones: [], sessions: [] });
const token = () => globalThis.crypto?.randomUUID?.() ?? Date.now().toString(36) + '-' + Math.random().toString(36).slice(2);
const number = (v: unknown): v is number => typeof v === 'number' && Number.isSafeInteger(v) && v >= 0;
const identifier = (s: unknown): s is string => typeof s === 'string' && /^[a-z0-9_-]{1,100}$/i.test(s) &&
    !Object.hasOwn(Object.prototype, s) && s !== 'prototype';

function read(): Envelope {
    const raw = window.localStorage.getItem(SESSION_KEY);
    if (raw === null) return empty();
    if (raw.length > READ_LIMIT) throw new Error('oversize');
    const env = JSON.parse(raw);
    if (!env || !number(env.envelope_rev) || !number(env.cleared_at) || typeof env.last_writer !== 'string' ||
        !Array.isArray(env.tombstones) || env.tombstones.length > MAX_TOMBSTONES || !env.tombstones.every(identifier) ||
        !Array.isArray(env.sessions)) throw new Error('invalid envelope');
    const seen = new Set<string>(env.tombstones);
    const sessions = env.sessions.filter((s: WorkspaceSession) => {
        if (!s || !identifier(s.id) || seen.has(s.id) || !number(s.created_at) || !number(s.updated_at) ||
            !number(s.revision) || !s.revision || !number(s.envelope_rev) || s.envelope_rev > env.envelope_rev ||
            (env.cleared_at > 0 && s.created_at <= env.cleared_at) ||
            !Array.isArray(s.turns) || !s.turns.length || !s.turns.every(validStoredTurn)) return false;
        seen.add(s.id);
        return true;
    });
    return { envelope_rev: env.envelope_rev, last_writer: env.last_writer, cleared_at: env.cleared_at,
        tombstones: env.tombstones, sessions };
}

export function loadSessions() {
    try { return { ...read(), error: false }; }
    catch { return { ...empty(), error: true }; }
}

export function newSession(env = loadSessions()): WorkspaceSession {
    const now = Math.max(Date.now(), env.cleared_at + 1);
    return { id: token(), created_at: now, updated_at: now, revision: 0, envelope_rev: env.envelope_rev, turns: [] };
}

const supportsLocks = () => typeof navigator !== 'undefined' && typeof navigator.locks?.request === 'function';
async function withStorageLock<T>(fn: () => T): Promise<T> {
    if (supportsLocks()) return navigator.locks.request(SESSION_KEY, { mode: 'exclusive' }, fn);
    // Best effort only. Without Web Locks a later tab can still overwrite a confirmed write.
    return fn();
}

function stored({ question, context, meta, route, text, source, components }: DisplayTurn): StoredTurn {
    return { question, context, meta, route, text, source, components };
}

const encode = (env: Envelope) => JSON.stringify({ ...env, sessions: env.sessions.map(s => ({
    id: s.id, created_at: s.created_at, updated_at: s.updated_at, revision: s.revision,
    envelope_rev: s.envelope_rev, turns: s.turns.map(stored),
})) });

type Action = { save: WorkspaceSession } | { remove: string } | { clear: true };
type Outcome = 'saved' | 'deleted' | 'too_large' | 'conflict' | 'unavailable' | 'invalid';
export interface StorageResult {
    status: Outcome;
    bestEffort: boolean;
    env: Envelope;
}

function bury(env: Envelope, id: string) {
    env.tombstones = [id, ...env.tombstones.filter(t => t !== id)].slice(0, MAX_TOMBSTONES);
}

function update(env: Envelope, action: Action): Outcome {
    if ('clear' in action) {
        env.cleared_at = Math.max(Date.now(), env.cleared_at, ...env.sessions.map(s => s.created_at));
        env.sessions = [];
    } else if ('remove' in action) {
        if (!identifier(action.remove)) return 'invalid';
        env.sessions = env.sessions.filter(s => s.id !== action.remove);
        bury(env, action.remove);
    } else {
        const s = action.save;
        if (!identifier(s.id) || !s.turns.length || !number(s.created_at) || !number(s.revision) ||
            !number(s.envelope_rev)) return 'invalid';
        const old = env.sessions.find(row => row.id === s.id);
        if (env.tombstones.includes(s.id) || (env.cleared_at > 0 && s.created_at <= env.cleared_at) ||
            (!old && s.revision > 0 && s.envelope_rev <= env.envelope_rev) ||
            s.envelope_rev > env.envelope_rev || (old && old.created_at !== s.created_at)) return 'deleted';
        const turns = [...(old?.turns ?? [])];
        const ids = new Set(turns.map(t => t.meta.turn_id));
        for (const t of s.turns) {
            if (ids.has(t.meta.turn_id)) continue;
            const raw = JSON.stringify(stored(t));
            if (raw.length > WRITE_LIMIT) return 'too_large';
            const copy = JSON.parse(raw);
            if (!validStoredTurn(copy)) return 'invalid';
            turns.push(copy);
            ids.add(t.meta.turn_id);
        }
        const next = { ...s, turns, updated_at: Math.max(s.created_at, Date.now()),
            envelope_rev: env.envelope_rev + 1, revision: (old?.revision ?? 0) + 1 };
        env.sessions = [next, ...env.sessions.filter(row => row.id !== s.id)];
    }
    env.envelope_rev++;
    env.last_writer = token();
    return 'saved';
}

async function mutate(action: Action): Promise<StorageResult> {
    const bestEffort = !supportsLocks();
    try {
        return await withStorageLock((): StorageResult => {
            for (let attempt = 0; attempt < 3; attempt++) {
                const env = read();
                const status = update(env, action);
                if (status !== 'saved') return { status, bestEffort, env };
                // Test the entire updated thread before evicting any other thread.
                if ('save' in action && encode({ ...env, sessions: env.sessions.slice(0, 1) }).length > WRITE_LIMIT)
                    return { status: 'too_large', bestEffort, env: read() };
                let raw = encode(env);
                while (raw.length > WRITE_LIMIT && env.sessions.length > 1) {
                    bury(env, env.sessions.pop()!.id);
                    raw = encode(env);
                }
                if (raw.length > WRITE_LIMIT) return { status: 'too_large', bestEffort, env: read() };
                window.localStorage.setItem(SESSION_KEY, raw);
                const check = read();
                if (check.last_writer === env.last_writer) return { status, bestEffort, env: check };
            }
            return { status: 'conflict', bestEffort, env: read() };
        });
    } catch {
        return { status: 'unavailable', bestEffort, env: empty() };
    }
}

export const saveSession = (save: WorkspaceSession) => mutate({ save });
export const deleteSession = (remove: string) => mutate({ remove });
export const clearSessions = () => mutate({ clear: true });
