() => {
            if (window.__imApi) return; // 已注入
            // ── protobuf 编码 ──
            function encodeVarint(value) {
                const bytes = [];
                let v = typeof value === 'bigint' ? value : BigInt(value);
                do {
                    let b = Number(v & 0x7Fn);
                    v >>= 7n;
                    if (v > 0n) b |= 0x80;
                    bytes.push(b);
                } while (v > 0n);
                if (bytes.length === 0) bytes.push(0);
                return new Uint8Array(bytes);
            }
            function encodeTag(fn, wt) { return encodeVarint((fn << 3) | wt); }
            function encodeString(fn, s) {
                const e = new TextEncoder().encode(s);
                return concatArrays([encodeTag(fn, 2), encodeVarint(e.length), e]);
            }
            function encodeVarintField(fn, v) { return concatArrays([encodeTag(fn, 0), encodeVarint(v)]); }
            function encodeBytes(fn, d) { return concatArrays([encodeTag(fn, 2), encodeVarint(d.length), d]); }
            function concatArrays(arrs) {
                const t = arrs.reduce((s, a) => s + a.length, 0);
                const r = new Uint8Array(t); let o = 0;
                for (const a of arrs) { r.set(a, o); o += a.length; }
                return r;
            }

            // ── protobuf 解码 ──
            function decodeVarint(buf, pos) {
                const [value, next] = decodeVarintBig(buf, pos);
                if (value > 0xffffffffn) throw new Error('Invalid tag or length');
                return [Number(value), next];
            }
            function decodeVarintBig(buf, pos) {
                let result = 0n;
                for (let i = 0; i < 10 && pos < buf.length; i++) {
                    const b = buf[pos++];
                    if (i === 9 && b > 1) break;
                    result |= BigInt(b & 0x7F) << BigInt(i * 7);
                    if (b < 128) return [result, pos];
                }
                throw new Error('Invalid varint');
            }
            function extractField(buf, targetField) {
                let pos = 0;
                while (pos < buf.length) {
                    let tag; [tag, pos] = decodeVarint(buf, pos);
                    const fn = tag >> 3, wt = tag & 7;
                    if (wt === 0) { let v; [v, pos] = decodeVarintBig(buf, pos); }
                    else if (wt === 2) { let len; [len, pos] = decodeVarint(buf, pos); if (fn === targetField) return buf.slice(pos, pos + len); pos += len; }
                    else if (wt === 1) pos += 8; else if (wt === 5) pos += 4; else break;
                }
                return null;
            }

            function buildRequest(convId, cursor, timestamp, convType, inboxType) {
                const inner = concatArrays([
                    encodeString(1, convId), encodeVarintField(2, convType || 1),
                    encodeVarintField(3, cursor), encodeVarintField(4, 1),
                    encodeVarintField(5, timestamp), encodeVarintField(6, 50),
                ]);
                const queryMsg = encodeBytes(301, inner);
                return concatArrays([
                    encodeVarintField(1, 301), encodeVarintField(2, 10027),
                    encodeString(3, '0.1.6'), encodeString(4, ''),
                    encodeVarintField(5, 3), encodeVarintField(6, inboxType == null ? 1 : inboxType),
                    encodeString(7, 'fef1a80:p/lzg/store'),
                    encodeBytes(8, queryMsg), encodeString(9, '0'),
                    encodeString(11, 'douyin_pc'), encodeString(14, '360000'),
                    encodeVarintField(18, 1), encodeString(21, 'douyin_pc'),
                ]);
            }

            function parseMessage(buf) {
                const r = {}; let pos = 0;
                while (pos < buf.length) {
                    let tag; [tag, pos] = decodeVarint(buf, pos);
                    const fn = tag >>> 3, wt = tag & 7;
                    if (!fn || (fn === 11 && wt !== 0)) throw new Error('Invalid message field');
                    if (wt === 0) { let v; [v, pos] = decodeVarintBig(buf, pos);
                        if (fn===3) r.server_id=v.toString(); else if (fn===4) r.created_at_us=v.toString();
                        else if (fn===5) r.order=v.toString(); else if (fn===7) r.sender_uid=v.toString();
                        else if (fn===6) r.type_code=Number(v);
                        else if (fn===11) {
                            const timestamp = v >= 1000000000000n && v < 253402300800000n;
                            if (r.is_recalled !== undefined || (v !== 0n && v !== 1n && !timestamp)) throw new Error('Invalid recall flag');
                            r.is_recalled=Number(v);
                        }
                        // f12 在正常消息上也为 0，不能当作正文或引用中的可见性标记。
                    } else if (wt === 2) { let len; [len, pos] = decodeVarint(buf, pos);
                        if (len < 0 || pos + len > buf.length) throw new Error('Invalid message length');
                        const slice = buf.slice(pos, pos+len);
                        if (fn===1) r.conv_id=new TextDecoder().decode(slice);
                        else if (fn===8) { try { r.content_json=new TextDecoder().decode(slice); } catch {} }
                        // Field 14: 发送者 sec_uid。群聊补全昵称/头像的唯一线索——
                        // IM 用户信息接口只认 sec_uid，不认 f7 的数字 uid。
                        else if (fn===14) { try { r.sender_sec_uid=new TextDecoder().decode(slice); } catch {} }
                        else if (fn===18 && len <= 2 * 1024 * 1024) {
                            // 引用 f1 为消息 ID，f2 为 JSON。与 HTTP 路径传递相同的可见性及撤回标记。
                            try {
                                const entries = readEntries(slice);
                                const id = entries.find(e => e.fn === 1 && (e.wt === 0 || e.wt === 2));
                                const raw = entries.find(e => e.fn === 2 && e.wt === 2);
                                if (id && raw) {
                                    const obj = JSON.parse(decodeText(raw.val));
                                    if (obj && typeof obj === 'object' && !Array.isArray(obj)) {
                                        const ref = {server_id: id.wt === 0 ? id.val.toString() : decodeText(id.val)};
                                        for (const key of ['content', 'nickname', 'refmsg_content', 'type_code', 'visible',
                                                'is_recalled', 'recall', 'isRecalled', 'refmsg_is_recalled']) {
                                            if (Object.prototype.hasOwnProperty.call(obj, key)) ref[key] = obj[key];
                                        }
                                        r._ref_msg = ref;
                                    }
                                }
                            } catch {}
                        }
                        pos += len;
                    } else if (wt === 1) pos += 8; else if (wt === 5) pos += 4; else throw new Error('Invalid message type');
                }
                if (pos !== buf.length) throw new Error('Invalid message length');
                return r;
            }

            function uniqueValue(entries, field, wire) {
                const values = entries.filter(e => e.fn === field && e.wt === wire);
                if (values.length > 1) throw new Error('Duplicate field');
                return values[0]?.val;
            }

            function parseResponse(data) {
                const top = readEntries(data, true);
                const status = uniqueValue(top, 3, 0);
                if (status !== 0n && status !== 200n) {
                    const error = status === 8n ? 'auth' : status === 429n ? 'rate'
                        : status === undefined ? 'parse' : 'blocked';
                    return { msgs: [], error };
                }
                const f6 = uniqueValue(top, 6, 2);
                if (!f6) return { msgs: [], error: 'parse' };
                const f301 = uniqueValue(readEntries(f6, true), 301, 2);
                if (!f301) return { msgs: [], error: 'parse' };
                const entries = readEntries(f301, true);
                if (entries.some(e => (e.fn === 1 && e.wt !== 2) ||
                    ((e.fn === 2 || e.fn === 3) && e.wt !== 0))) throw new Error('Invalid page');
                const msgs = entries.filter(e => e.fn === 1 && e.wt === 2).map(e => parseMessage(e.val));
                const nextTs = uniqueValue(entries, 2, 0)?.toString() ?? null;
                const hasMore = Number(uniqueValue(entries, 3, 0) ?? 0n);
                if (hasMore !== 0 && hasMore !== 1) throw new Error('Invalid page');
                return { msgs, nextTs, hasMore };
            }

            // ── 新版 IM 会话列表直连（不依赖页面 conversationStore/IndexedDB） ──
            function readEntries(buf, strict = false) {
                const out = []; let pos = 0;
                while (pos < buf.length) {
                    if (out.length >= 100000) throw new Error('Too many fields');
                    let tag; [tag, pos] = decodeVarint(buf, pos);
                    const fn = tag >>> 3, wt = tag & 7;
                    if (!fn) {
                        if (strict) throw new Error('Invalid field');
                        break;
                    }
                    if (wt === 0) {
                        let v; [v, pos] = decodeVarintBig(buf, pos);
                        out.push({fn, wt, val: v});
                    } else if (wt === 2) {
                        let len; [len, pos] = decodeVarint(buf, pos);
                        if (pos + len > buf.length) {
                            if (strict) throw new Error('Invalid length');
                            break;
                        }
                        out.push({fn, wt, val: buf.slice(pos, pos + len)});
                        pos += len;
                    } else if (wt === 1) {
                        if (pos + 8 > buf.length) {
                            if (strict) throw new Error('Invalid length');
                            break;
                        }
                        out.push({fn, wt, val: buf.slice(pos, pos + 8)});
                        pos += 8;
                    } else if (wt === 5) {
                        if (pos + 4 > buf.length) {
                            if (strict) throw new Error('Invalid length');
                            break;
                        }
                        out.push({fn, wt, val: buf.slice(pos, pos + 4)});
                        pos += 4;
                    } else {
                        if (strict) throw new Error('Unknown wire type');
                        break;
                    }
                }
                return out;
            }
            function decodeText(bytes) {
                try { return new TextDecoder('utf-8', {fatal: true}).decode(bytes); } catch (e) { return ''; }
            }
            function parseParticipant(buf) {
                const p = {uid: '', alias: '', secUid: '', avatar: ''};
                for (const e of readEntries(buf)) {
                    if (e.wt === 0 && e.fn === 1) p.uid = e.val.toString();
                    else if (e.wt === 2 && e.fn === 4) p.alias = decodeText(e.val);
                    else if (e.wt === 2 && e.fn === 5) p.secUid = decodeText(e.val);
                    else if (e.wt === 2 && e.fn === 40) p.avatar = decodeText(e.val);
                }
                return p;
            }
            function parseConversationInfo(buf) {
                const c = {id: '', shortId: '', type: 0, inboxType: 1, name: '', icon: '',
                           participants: [], userInfo: null};
                for (const e of readEntries(buf)) {
                    if (e.fn === 1 && e.wt === 2) c.id = decodeText(e.val);
                    else if (e.fn === 2 && e.wt === 0) {
                        // conversation_short_id 为 int64，用无符号值转字符串避免 JS 精度丢失
                        c.shortId = e.val.toString();
                    } else if (e.fn === 3 && e.wt === 0) c.type = Number(e.val);
                    else if (e.fn === 9 && e.wt === 0) c.inboxType = Number(e.val);
                    else if (e.fn === 6 && e.wt === 2) {
                        for (const sub of readEntries(e.val)) {
                            if (sub.fn === 1 && sub.wt === 2) {
                                const p = parseParticipant(sub.val);
                                if (p.uid || p.alias || p.secUid) c.participants.push(p);
                            }
                        }
                    } else if (e.fn === 20 && e.wt === 2) {
                        c.userInfo = parseParticipant(e.val);
                    } else if (e.fn === 50 && e.wt === 2) {
                        for (const sub of readEntries(e.val)) {
                            if (sub.fn === 5 && sub.wt === 2) c.name = decodeText(sub.val);
                            else if (sub.fn === 7 && sub.wt === 2) c.icon = decodeText(sub.val);
                        }
                    }
                }
                if (c.userInfo && (c.userInfo.uid || c.userInfo.secUid)) {
                    const seen = new Set(c.participants.map(p => p.uid || p.secUid));
                    if (!seen.has(c.userInfo.uid || c.userInfo.secUid)) c.participants.push(c.userInfo);
                }
                return c;
            }
            function parseConversationListResponse(data) {
                let statusCode = null, errorDesc = '', httpStatus = 200;
                const top = readEntries(data);
                for (const e of top) {
                    if (e.fn === 3 && e.wt === 0) statusCode = Number(e.val);
                    else if (e.fn === 4 && e.wt === 2) errorDesc = decodeText(e.val);
                }
                const body = top.find(e => e.fn === 6 && e.wt === 2);
                const inner = body ? extractField(body.val, 2006) : null;
                const list = []; let hasMore = false, nextCursor = '';
                if (inner) {
                    for (const e of readEntries(inner)) {
                        if (e.fn === 1 && e.wt === 2) list.push(parseConversationInfo(e.val));
                        else if (e.fn === 2 && e.wt === 0) hasMore = Boolean(Number(e.val));
                        else if (e.fn === 3 && e.wt === 0) nextCursor = e.val.toString();
                    }
                }
                return {list, hasMore, nextCursor, statusCode, errorDesc, httpStatus};
            }
            function buildConversationListRequest(conType, cursor, limit, deviceId) {
                const inner = concatArrays([
                    encodeVarintField(1, 1), // sort_type: JOIN_TIME
                    encodeVarintField(2, BigInt(cursor || '0')),
                    encodeVarintField(3, conType),
                    encodeVarintField(4, limit || 100),
                ]);
                const reqBody = encodeBytes(2006, inner);
                return concatArrays([
                    encodeVarintField(1, 2006),
                    encodeVarintField(2, BigInt(Date.now() % 1000000000)),
                    encodeString(3, ''), encodeString(4, ''),
                    encodeVarintField(5, 3), // refer: PC
                    encodeVarintField(6, 1), // inbox_type: 主收件箱
                    encodeString(7, ''),
                    encodeBytes(8, reqBody),
                    encodeString(9, String(deviceId || '0')),
                    encodeString(10, ''),
                    encodeString(11, 'douyin_pc'),
                    encodeString(12, ''), encodeString(13, ''),
                    encodeString(14, '360010'),
                    encodeVarintField(18, 1), // SESSION_AUTH：使用浏览器 Cookie
                    encodeString(21, 'douyin_web'),
                ]);
            }
            function buildInitRequest(pageNo, version, convLimit, msgLimit, deviceId, inboxType) {
                const innerParts = [];
                if (version && String(version) !== '0') innerParts.push(encodeVarintField(1, BigInt(version)));
                innerParts.push(encodeVarintField(2, pageNo || 0));
                innerParts.push(encodeVarintField(3, convLimit || 20));
                innerParts.push(encodeVarintField(4, msgLimit || 1));
                const inner = concatArrays(innerParts);
                const reqBody = encodeBytes(2043, inner);
                return concatArrays([
                    encodeVarintField(1, 2043),
                    encodeVarintField(2, BigInt(Date.now() % 1000000000)),
                    encodeString(3, ''), encodeString(4, ''),
                    encodeVarintField(5, 3), // refer: PC
                    encodeVarintField(6, inboxType == null ? 1 : inboxType),
                    encodeString(7, ''),
                    encodeBytes(8, reqBody),
                    encodeString(9, String(deviceId || '0')),
                    encodeString(10, ''),
                    encodeString(11, 'douyin_pc'),
                    encodeString(12, ''), encodeString(13, ''),
                    encodeString(14, '360010'),
                    encodeVarintField(18, 1), // SESSION_AUTH：使用浏览器 Cookie
                    encodeString(21, 'douyin_web'),
                ]);
            }
            function parseInitResponse(data) {
                let statusCode = null, errorDesc = '', httpStatus = 200;
                const top = readEntries(data);
                for (const e of top) {
                    if (e.fn === 3 && e.wt === 0) statusCode = Number(e.val);
                    else if (e.fn === 4 && e.wt === 2) errorDesc = decodeText(e.val);
                }
                const body = top.find(e => e.fn === 6 && e.wt === 2);
                const inner = body ? extractField(body.val, 2043) : null;
                const list = []; let hasMore = false, nextVersion = '';
                if (inner) {
                    for (const e of readEntries(inner)) {
                        if (e.fn === 1 && e.wt === 2) {
                            // ConversationMessage: f1 ConversationInfoV2, f2 最近消息
                            let conv = null;
                            for (const sub of readEntries(e.val)) {
                                if (sub.fn === 1 && sub.wt === 2) { conv = parseConversationInfo(sub.val); break; }
                            }
                            if (conv && conv.id) list.push(conv);
                        } else if (e.fn === 2 && e.wt === 0) hasMore = Boolean(Number(e.val));
                        else if (e.fn === 3 && e.wt === 0) nextVersion = e.val.toString();
                    }
                }
                return {list, hasMore, nextVersion, statusCode, errorDesc, httpStatus};
            }
            async function xhrPost(url, reqBody, timeout) {
                return await new Promise((resolve, reject) => {
                    const xhr = new XMLHttpRequest();
                    xhr.open('POST', url);
                    xhr.setRequestHeader('Content-Type', 'application/x-protobuf');
                    xhr.setRequestHeader('Accept', 'application/x-protobuf');
                    xhr.responseType = 'arraybuffer';
                    xhr.withCredentials = true;
                    xhr.timeout = timeout || 30000;
                    xhr.onload = () => resolve({status: xhr.status, data: new Uint8Array(xhr.response || new ArrayBuffer(0))});
                    xhr.onerror = () => reject(new Error('XHR failed'));
                    xhr.ontimeout = () => reject(new Error('XHR timeout'));
                    xhr.send(reqBody.buffer);
                });
            }

            // ── API 调用 ──
            window.__imApi = {
                buildRequest, parseResponse,
                buildConversationListRequest, parseConversationListResponse,
                buildInitRequest, parseInitResponse,
                callInit: async function(pageNo, version, convLimit, msgLimit, deviceId, inboxType, retries = 2) {
                    let lastErr = null;
                    for (let attempt = 0; attempt < retries; attempt++) {
                        try {
                            const body = buildInitRequest(pageNo, version, convLimit, msgLimit, deviceId, inboxType);
                            const res = await xhrPost('https://imapi.douyin.com/v1/message/get_message_by_init', body, 30000);
                            const parsed = parseInitResponse(res.data);
                            parsed.httpStatus = res.status;
                            parsed.bytes = res.data.length;
                            return parsed;
                        } catch (e) {
                            lastErr = e;
                            if (attempt < retries - 1) await new Promise(r => setTimeout(r, 1200));
                        }
                    }
                    throw lastErr || new Error('init conversations failed');
                },
                fetchInitConversations: async function(deviceId, inboxType) {
                    const seen = new Map();
                    const errors = [];
                    let pageNo = 0, version = '', pages = 0;
                    const did = String(deviceId || '0');
                    for (; pageNo < 60; pageNo++) {
                        let r;
                        try {
                            r = await this.callInit(pageNo, version, 20, 1, did, inboxType == null ? 1 : inboxType);
                        } catch (e) {
                            errors.push({source: 'init', page: pageNo, error: String(e && e.message || e)});
                            break;
                        }
                        pages++;
                        if (r.httpStatus !== 200) {
                            errors.push({source: 'init', page: pageNo, httpStatus: r.httpStatus, statusCode: r.statusCode, error: r.errorDesc || '', bytes: r.bytes});
                            break;
                        }
                        if (r.statusCode === null || r.statusCode === undefined || (r.statusCode !== 0 && r.statusCode !== 200)) {
                            errors.push({source: 'init', page: pageNo, statusCode: r.statusCode, error: r.errorDesc || '', bytes: r.bytes});
                            break;
                        }
                        const list = r.list || [];
                        if (!list.length) break;
                        let added = 0;
                        for (const c of list) {
                            if (!c.id || seen.has(c.id)) continue;
                            seen.set(c.id, c);
                            added++;
                        }
                        if (!added) break;
                        if (!r.hasMore) break;
                        const nextVersion = r.nextVersion || '';
                        if (!nextVersion || nextVersion === version) break;
                        version = nextVersion;
                    }
                    return {list: Array.from(seen.values()), errors, pages};
                },
                callConversationList: async function(conType, cursor, limit, deviceId, retries = 2) {
                    let lastErr = null;
                    for (let attempt = 0; attempt < retries; attempt++) {
                        try {
                            const body = buildConversationListRequest(conType, cursor || '0', limit || 100, deviceId);
                            const res = await xhrPost('https://imapi.douyin.com/v1/conversation/list', body, 30000);
                            const parsed = parseConversationListResponse(res.data);
                            parsed.httpStatus = res.status;
                            parsed.bytes = res.data.length;
                            return parsed;
                        } catch (e) {
                            lastErr = e;
                            if (attempt < retries - 1) await new Promise(r => setTimeout(r, 1200));
                        }
                    }
                    throw lastErr || new Error('conversation list failed');
                },
                fetchAllConversations: async function(deviceId) {
                    const seen = new Map();
                    const errors = [];
                    const counts = {};
                    const api = this;
                    let did = String(deviceId || '').trim();
                    if (!did || did === '0') {
                        try {
                            const me = window.userInfoStore && window.userInfoStore.curLoginUserInfo;
                            did = String(me && me.uid || '');
                        } catch (e) {}
                    }
                    if (!did || did === '0') did = '7' + String(Date.now()) + String(Math.floor(Math.random() * 1000)).padStart(3, '0');
                    // 优先走新版 IM 初始化同步接口：页面/无头首次启动时 SDK 用它拉取主收件箱会话
                    const initResult = await api.fetchInitConversations(did, 1);
                    for (const err of (initResult.errors || [])) errors.push(err);
                    counts['init'] = (initResult.list || []).length;
                    if (initResult.list && initResult.list.length) {
                        return {list: initResult.list, errors, counts, initPages: initResult.pages || 0};
                    }
                    async function fetchType(conType) {
                        let cursor = '0';
                        let addedTotal = 0;
                        let lastPageKey = '';
                        for (let page = 0; page < 60; page++) {
                            let r;
                            try {
                                r = await api.callConversationList(conType, cursor, 100, did);
                            } catch (e) {
                                errors.push({conType, error: String(e && e.message || e)});
                                break;
                            }
                            if (r.httpStatus !== 200) {
                                errors.push({source: 'list', conType, httpStatus: r.httpStatus, statusCode: r.statusCode, error: r.errorDesc || '', bytes: r.bytes});
                                break;
                            }
                            if (r.statusCode === null || r.statusCode === undefined ||
                                (r.statusCode !== 0 && r.statusCode !== 200)) {
                                errors.push({source: 'list', conType, statusCode: r.statusCode, error: r.errorDesc || '', bytes: r.bytes});
                                break;
                            }
                            const list = r.list || [];
                            if (!list.length) break;
                            const pageKey = list.map(c => c.id).join('|');
                            if (pageKey === lastPageKey) break;
                            lastPageKey = pageKey;
                            let added = 0;
                            for (const c of list) {
                                if (!c.id || seen.has(c.id)) continue;
                                seen.set(c.id, c);
                                added++;
                            }
                            addedTotal += added;
                            if (!r.hasMore) break;
                            const next = r.nextCursor || '';
                            if (!next || next === cursor) break;
                            cursor = next;
                        }
                        counts[String(conType)] = addedTotal;
                        return addedTotal;
                    }
                    // 0 为不限定类型；同时补查单聊(1)与群聊(2)，服务端按类型过滤时也能拿到完整列表
                    for (const ct of [0, 1, 2]) await fetchType(ct);
                    return {list: Array.from(seen.values()), errors, counts};
                },
                call: async function(convId, cursor, timestamp, retries = 3, convType = 1, inboxType = 1) {
                    for (let attempt = 0; attempt < retries; attempt++) {
                        try {
                            const result = await new Promise((resolve, reject) => {
                                const reqBody = buildRequest(convId, BigInt(cursor), BigInt(timestamp), convType, inboxType);
                                const xhr = new XMLHttpRequest();
                                xhr.open('POST', 'https://imapi.douyin.com/v1/message/get_by_conversation');
                                xhr.setRequestHeader('Content-Type', 'application/x-protobuf');
                                xhr.setRequestHeader('Accept', 'application/x-protobuf');
                                xhr.responseType = 'arraybuffer';
                                xhr.withCredentials = true;
                                xhr.timeout = 30000;
                                xhr.onload = () => resolve({ status: xhr.status, data: new Uint8Array(xhr.response) });
                                xhr.onerror = () => reject(new Error('XHR failed'));
                                xhr.ontimeout = () => reject(new Error('XHR timeout'));
                                xhr.send(reqBody.buffer);
                            });
                            return result;
                        } catch (e) {
                            if (attempt < retries - 1) {
                                const wait = (attempt + 1) * 3000;
                                console.log('[imApi] call attempt ' + (attempt+1) + '/' + retries + ' failed: ' + e.message + ', retry in ' + (wait/1000) + 's');
                                await new Promise(r => setTimeout(r, wait));
                            } else {
                                throw e;
                            }
                        }
                    }
                },
                fetchBatch: async function(convId, cursor, timestamp, maxPages, convType = 1, inboxType = 1) {
                    const allMsgs = [];
                    let ts = timestamp;
                    let hasMore = 1;
                    const fail = error => ({ msgs: [], hasMore: 0, nextTs: null, error });
                    if (!Number.isInteger(maxPages) || maxPages < 1 || maxPages > 5) return fail('parse');
                    for (let i = 0; i < maxPages && hasMore; i++) {
                        let r;
                        try {
                            r = await this.call(convId, cursor, ts, 1, convType, inboxType);
                        } catch {
                            return fail('network');
                        }
                        if (r.status === 401) return fail('auth');
                        if (r.status === 429) return fail('rate');
                        if (r.status !== 200) return fail(r.status === 403 ? 'blocked' : 'network');
                        if (r.data.length > 8 * 1024 * 1024) return fail('limit');
                        try {
                            const p = this.parseResponse(r.data);
                            if (p.error) return fail(p.error);
                            if (p.msgs.some(m => !m.server_id || m.conv_id !== convId)) return fail('parse');
                            if (p.hasMore && (!p.msgs.length || !p.nextTs || BigInt(p.nextTs) >= BigInt(ts))) {
                                return fail('parse');
                            }
                            for (const m of p.msgs) allMsgs.push(m);
                            hasMore = p.hasMore;
                            ts = p.nextTs;
                        } catch {
                            return fail('parse');
                        }
                    }
                    return { msgs: allMsgs, nextTs: ts, hasMore };
                },
            };
        }
