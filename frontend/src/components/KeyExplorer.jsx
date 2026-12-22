// frontend/src/components/KeyExplorer.jsx
// Browse the blueprint by building an info-set key directly from the
// abstraction vocabulary (or by pasting a raw key).
import React, { useEffect, useState } from 'react';
import { getAbstractions, getStrategyByKey } from '../api';
import StrategyResult from './StrategyResult';

const LABEL = 'block mb-2 text-xs uppercase tracking-wider text-neutral-500';
const SELECT = 'px-3 py-2 rounded-lg bg-black/60 border border-neutral-700 ' +
    'text-neutral-100 text-sm focus:border-amber-500 focus:outline-none';
const chip = 'px-3 py-1.5 rounded-lg text-sm bg-neutral-800 text-neutral-200 ' +
    'hover:bg-neutral-700 transition-colors';

// Pattern chars that are LEGAL per street, so the builder can't offer a char that
// makes an impossible key (BUG-018): 'o'/'2' are postflop-only (overbets), 'x' is a
// preflop open only. 'f' (fold) is excluded everywhere (a fold ends the hand).
const PREFLOP_CHARS = new Set(['k', 'c', 's', 'm', 'l', 'x', 'a']);
const POSTFLOP_CHARS = new Set(['k', 'c', 's', 'm', 'l', 'o', '2', 'a']);

// Parse a raw info-set key back into dropdown fields, so hand-editing the key
// keeps the dropdowns in sync (otherwise the next dropdown change silently
// rebuilds the key from stale state and clobbers the edit). Returns null for an
// unparseable/free-form string (dropdowns are then left as-is).
const parseKey = (text) => {
    const m = text.trim().match(/^(pf_\d+)_(.*)$/);
    if (!m) return null;
    const bucket = m[1];
    const rest = m[2].split('_');
    if (rest[0] === 'ip' || rest[0] === 'oop') {
        // preflop: {bucket}_{position}_{pattern}
        return { street: 'preflop', bucket, position: rest[0],
            pattern: rest.slice(1).join('_') };
    }
    if (rest.length >= 4 && (rest[1] === 'ip' || rest[1] === 'oop')
        && ['flop', 'turn', 'river'].includes(rest[2])) {
        // postflop: {bucket}_{strength}_{position}_{street}[_r{spr}][_t{tags}]_{pattern}
        // (the SPR band and history tags are on v3 keys only; pattern chars never
        // start with 'r' or 't').
        const strength = Number(rest[0]);
        if (Number.isInteger(strength)) {
            const tail = rest.slice(3);
            let spr = null, tags = null;
            if (tail.length > 1 && /^r\d+$/.test(tail[0])) spr = Number(tail.shift().slice(1));
            if (tail.length > 1 && /^t[nio]*$/.test(tail[0])) tags = tail.shift().slice(1);
            return { street: rest[2], bucket, strength, position: rest[1], spr, tags,
                pattern: tail.join('_') };
        }
    }
    return null;
};

function KeyExplorer() {
    const [abstractions, setAbstractions] = useState(null);

    const [street, setStreet] = useState('preflop');
    const [bucket, setBucket] = useState('pf_9');
    const [strength, setStrength] = useState(4);
    const [position, setPosition] = useState('ip');
    const [pattern, setPattern] = useState('');
    const [spr, setSpr] = useState(3);          // v3 keys: street-start SPR band
    const [tags, setTags] = useState('');       // v3 keys: last bettor per earlier street
    const [keyText, setKeyText] = useState('pf_9_ip_');

    const [result, setResult] = useState(null);
    const [loading, setLoading] = useState(false);
    const [error, setError] = useState(null);

    useEffect(() => {
        // alive flag prevents a late-resolving fetch from setting state on an
        // unmounted component (React warning + potential ghost data on
        // tab-switch or page navigation).
        let alive = true;
        getAbstractions()
            .then((a) => { if (alive) setAbstractions(a); })
            .catch((e) => { if (alive) setError(e.message); });
        return () => { alive = false; };
    }, []);

    // The served blueprint's key layout (/api/abstractions keyFormat): v3 postflop keys
    // add the street-start SPR band (`r{spr}`) and the last bettor of each earlier
    // street (`t{tags}`, most recent first); v2 keys have neither.
    const kf = abstractions?.keyFormat || {};
    const sprOn = (s) => (kf.sprStreets || []).includes(s);
    const tagLen = (s) => (kf.tagCounts || {})[s] || 0;
    const fitTags = (t, s) => {
        const n = tagLen(s);
        return (String(t || '').replace(/[^nio]/g, '') + 'n'.repeat(n)).slice(0, n);
    };
    const tagLabel = (s, i) =>
        (s === 'turn' && i === 0 ? 'Last bettor on the flop' : 'Last bettor preflop');

    const composeKey = (s, b, st, pos, pat, sp, tg) =>
        s === 'preflop'
            ? `${b}_${pos}_${pat}`
            : `${b}_${st}_${pos}_${s}${sprOn(s) ? `_r${sp}` : ''}`
              + `${tagLen(s) ? `_t${tg}` : ''}_${pat}`;

    // Postflop bucket count is per-street (e.g. 30 flop / 24 turn / 10 river for v2, served by
    // /api/abstractions from the live centroids -- the literal K is whatever they define), so a
    // bucket valid on the flop may be out of range on the river - clamp it.
    const bucketsForStreet = (s) =>
        (s === 'preflop' ? [] : (abstractions?.postflopBuckets?.[s] || []));

    // Start-bucket vocabulary per street: FINE (pf_0..168, lossless) preflop, COARSE (pf_0..9)
    // postflop. Used to clamp the selected bucket on a street switch (BUG-017).
    const startBucketsForStreet = (s) =>
        s === 'preflop'
            ? (abstractions?.preflopBuckets || [])
            : (abstractions?.preflopStartBuckets || abstractions?.preflopBuckets || []);

    // Any dropdown change rewrites the key text field.
    const sync = (next) => {
        const s = next.street ?? street;
        let b = next.bucket ?? bucket;
        let st = next.strength ?? strength;
        const pos = next.position ?? position;
        // The pattern is the CURRENT street's betting, so reset it on a street switch
        // (otherwise a postflop 'o'/'2' could carry into a preflop key, etc.).
        let pat = next.pattern ?? pattern;
        if (next.street !== undefined && next.street !== street) pat = '';
        // Clamp the start bucket into the new street's vocabulary, so a fine preflop
        // bucket (e.g. pf_27) can't leak into a coarse postflop key + desync the
        // dropdown when switching streets (BUG-017).
        const validBuckets = startBucketsForStreet(s);
        if (validBuckets.length && !validBuckets.includes(b)) {
            const idx = parseInt(String(b).split('_')[1], 10);
            b = validBuckets[Math.min(Number.isFinite(idx) ? idx : 0, validBuckets.length - 1)];
        }
        const buckets = bucketsForStreet(s);
        if (buckets.length && st > buckets.length - 1) st = buckets.length - 1;
        const sp = next.spr ?? spr;
        const tg = fitTags(next.tags ?? tags, s);
        if (next.spr !== undefined) setSpr(next.spr);
        if (tg !== tags) setTags(tg);
        if (next.street !== undefined) setStreet(next.street);
        if (next.bucket !== undefined || b !== bucket) setBucket(b);
        if (next.strength !== undefined || st !== strength) setStrength(st);
        if (next.position !== undefined) setPosition(next.position);
        if (next.pattern !== undefined || pat !== pattern) setPattern(pat);
        setKeyText(composeKey(s, b, st, pos, pat, sp, tg));
    };

    // Clamp a parsed key into a LEGAL, in-vocabulary key (the same guards the
    // dropdown builder enforces, applied to a pasted/typed key): start bucket into
    // the street's vocabulary, strength into [0, maxBucket], and pattern down to the
    // chars legal on that street. Defeats the paste path bypassing BUG-017/018.
    const canonicalize = (p) => {
        let b = p.bucket;
        const validBuckets = startBucketsForStreet(p.street);
        if (validBuckets.length && !validBuckets.includes(b)) {
            const idx = parseInt(String(b).split('_')[1], 10);
            b = validBuckets[Math.min(Math.max(Number.isFinite(idx) ? idx : 0, 0),
                validBuckets.length - 1)];
        }
        let st = 0;
        if (p.street !== 'preflop') {
            const buckets = bucketsForStreet(p.street);
            st = Math.max(0, Number.isInteger(p.strength) ? p.strength : 0);
            if (buckets.length) st = Math.min(st, buckets.length - 1);
        }
        const allowed = p.street === 'preflop' ? PREFLOP_CHARS : POSTFLOP_CHARS;
        const pat = [...(p.pattern || '')].filter((c) => allowed.has(c)).join('');
        const maxSpr = Math.max(0, (kf.sprBuckets || []).length - 1);
        const sp = Math.min(Math.max(Number.isInteger(p.spr) ? p.spr : 3, 0), maxSpr);
        return { street: p.street, bucket: b, strength: st,
            position: p.position, pattern: pat, spr: sp, tags: fitTags(p.tags, p.street) };
    };

    // Editable key field: update the text, and if it parses, sync the dropdowns to
    // the CLAMPED fields (so a pasted out-of-vocab bucket / strength / illegal char
    // can't desync the dropdowns). Text itself is left as typed so editing is smooth;
    // lookup() canonicalizes it before querying.
    const onKeyTextEdit = (text) => {
        setKeyText(text);
        const p = parseKey(text);
        if (!p) return;
        const c = canonicalize(p);
        setStreet(c.street);
        setBucket(c.bucket);
        setStrength(c.strength);
        setPosition(c.position);
        setPattern(c.pattern);
        setSpr(c.spr);
        setTags(c.tags);
    };

    const lookup = async () => {
        const raw = keyText.trim();
        if (!raw) { setError('Key is empty'); return; }
        const p = parseKey(raw);
        if (!p) {
            setError('Not a valid info-set key. Use the builder above, or match the '
                + `format: ${kf.preflop || '{bucket}_{position}_{pattern}'}  or  `
                + `${kf.postflop || '{startBucket}_{strength}_{position}_{street}_{pattern}'}.`);
            return;
        }
        // Only ever query a well-formed, legal key; show the normalized form.
        const c = canonicalize(p);
        const key = composeKey(c.street, c.bucket, c.strength, c.position, c.pattern,
            c.spr, c.tags);
        setKeyText(key);
        setStreet(c.street); setBucket(c.bucket); setStrength(c.strength);
        setPosition(c.position); setPattern(c.pattern); setSpr(c.spr); setTags(c.tags);
        setError(null);
        setLoading(true);
        setResult(null);
        try {
            setResult(await getStrategyByKey(key));
        } catch (e) {
            setError(e.message);
        } finally {
            setLoading(false);
        }
    };

    if (!abstractions) {
        return (
            <div className="text-neutral-500">
                {error || 'Loading abstractions…'}
            </div>
        );
    }

    // Offer only the pattern chars LEGAL on the selected street (BUG-018): excludes
    // fold everywhere, overbets ('o'/'2') preflop, and the 'x' open postflop -- so the
    // builder can't compose a structurally impossible key.
    const allowedChars = street === 'preflop' ? PREFLOP_CHARS : POSTFLOP_CHARS;
    const patternChars = Object.entries(abstractions.patternChars)
        .filter(([ch]) => ch !== 'f' && allowedChars.has(ch));

    return (
        <div>
            <p className="text-neutral-400 text-sm mb-6">
                Build a key from the abstraction buckets, or paste one directly.
            </p>

            <div className="flex flex-wrap gap-5 mb-6">
                <div>
                    <label className={LABEL}>Street</label>
                    <select className={SELECT} value={street}
                        onChange={(e) => sync({ street: e.target.value })}>
                        {abstractions.streets.map((s) => <option key={s}>{s}</option>)}
                    </select>
                </div>

                <div>
                    <label className={LABEL}>Starting-hand bucket</label>
                    <select className={SELECT} value={bucket}
                        onChange={(e) => sync({ bucket: e.target.value })}>
                        {/* Preflop keys use the FINE bucket list; postflop keys carry
                            the COARSE class as startBucket. Offering the fine list
                            postflop would build a key the coarse-keyed blueprint never
                            wrote. Fall back to preflopBuckets if the API predates the
                            split. */}
                        {(street === 'preflop'
                            ? abstractions.preflopBuckets
                            : (abstractions.preflopStartBuckets || abstractions.preflopBuckets)
                         ).map((b) => <option key={b}>{b}</option>)}
                    </select>
                </div>

                {street !== 'preflop' && (
                    <div>
                        <label className={LABEL}>Postflop bucket</label>
                        <select className={SELECT} value={strength}
                            onChange={(e) => sync({ strength: Number(e.target.value) })}>
                            {bucketsForStreet(street).map((b) => (
                                <option key={b} value={b}>{b}</option>
                            ))}
                        </select>
                    </div>
                )}

                {sprOn(street) && (
                    <div>
                        <label className={LABEL}>Stack-to-pot (street start)</label>
                        <select className={SELECT} value={spr}
                            onChange={(e) => sync({ spr: Number(e.target.value) })}>
                            {kf.sprBuckets.map((o) => (
                                <option key={o.value} value={o.value}>{o.label}</option>
                            ))}
                        </select>
                    </div>
                )}

                {Array.from({ length: tagLen(street) }).map((_, i) => (
                    <div key={`tag${i}`}>
                        <label className={LABEL}>{tagLabel(street, i)}</label>
                        <select className={SELECT} value={tags[i] || 'n'}
                            onChange={(e) => sync({
                                tags: fitTags(tags, street).slice(0, i) + e.target.value
                                    + fitTags(tags, street).slice(i + 1),
                            })}>
                            {kf.tags.map((o) => (
                                <option key={o.value} value={o.value}>{o.label}</option>
                            ))}
                        </select>
                    </div>
                ))}

                <div>
                    <label className={LABEL}>Position</label>
                    <select className={SELECT} value={position}
                        onChange={(e) => sync({ position: e.target.value })}>
                        {abstractions.positions.map((p) => (
                            <option key={p.value} value={p.value}>{p.label}</option>
                        ))}
                    </select>
                </div>
            </div>

            {/* Betting-pattern builder */}
            <div className="mb-6">
                <label className={LABEL}>Betting pattern (this street)</label>
                <div className="flex flex-wrap gap-2 mb-2">
                    {patternChars.map(([ch, name]) => (
                        <button key={ch} className={chip}
                            onClick={() => sync({ pattern: pattern + ch })}>
                            {ch} · {name}
                        </button>
                    ))}
                    <button className={chip}
                        onClick={() => sync({ pattern: pattern.slice(0, -1) })}>
                        ⌫ back
                    </button>
                    <button className={chip}
                        onClick={() => sync({ pattern: '' })}>clear</button>
                </div>
                <code className="text-sm text-neutral-500">pattern: &quot;{pattern}&quot;</code>
            </div>

            {/* Raw key (editable) */}
            <div className="mb-6">
                <label className={LABEL}>Info-set key (editable)</label>
                <input className={`${SELECT} w-full font-mono`}
                    value={keyText}
                    onChange={(e) => onKeyTextEdit(e.target.value)} />
            </div>

            <button onClick={lookup} disabled={loading}
                className="px-7 py-3 rounded-xl font-semibold bg-amber-500
                           text-neutral-950 hover:bg-amber-400 disabled:opacity-50
                           transition-colors">
                {loading ? 'Looking up…' : 'Look up strategy'}
            </button>

            <StrategyResult result={result} loading={loading} error={error} />
        </div>
    );
}

export default KeyExplorer;
