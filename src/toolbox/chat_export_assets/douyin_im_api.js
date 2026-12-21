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
                let result = 0, shift = 0;
                while (pos < buf.length) {
                    const b = buf[pos++]; result |= (b & 0x7F) << shift;
                    if ((b & 0x80) === 0) break; shift += 7; if (shift > 35) break;
                }
                return [result, pos];
            }
            function decodeVarintBig(buf, pos) {
                let result = 0n, shift = 0n;
                while (pos < buf.length) {
                    const b = buf[pos++]; result |= BigInt(b & 0x7F) << shift;
                    if ((b & 0x80) === 0) break; shift += 7n;
                }
                return [result, pos];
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

            function buildRequest(convId, cursor, timestamp) {
                const inner = concatArrays([
                    encodeString(1, convId), encodeVarintField(2, 1),
                    encodeVarintField(3, cursor), encodeVarintField(4, 1),
                    encodeVarintField(5, timestamp), encodeVarintField(6, 50),
                ]);
                const queryMsg = encodeBytes(301, inner);
                return concatArrays([
                    encodeVarintField(1, 301), encodeVarintField(2, 10027),
                    encodeString(3, '0.1.6'), encodeString(4, ''),
                    encodeVarintField(5, 3), encodeVarintField(6, 0),
                    encodeString(7, 'fef1a80:p/lzg/store'),
                    encodeBytes(8, queryMsg), encodeString(9, '0'),
                    encodeString(11, 'douyin_pc'), encodeString(14, '360000'),
                    encodeVarintField(18, 1), encodeString(21, 'douyin_pc'),
                ]);
            }

            // 通用 protobuf 递归解析器（返回所有字段）
            function parseProto(buf, depth) {
                if (!depth) depth = 0;
                const fields = {}; let pos = 0;
                while (pos < buf.length) {
                    let tag; [tag, pos] = decodeVarint(buf, pos);
                    const fn = tag >> 3, wt = tag & 7;
                    if (fn === 0 || fn > 200) break;
                    if (wt === 0) {
                        let v; [v, pos] = decodeVarintBig(buf, pos);
                        fields['f'+fn] = v.toString();
                    } else if (wt === 2) {
                        let len; [len, pos] = decodeVarint(buf, pos);
                        if (pos + len > buf.length) break;
                        const slice = buf.slice(pos, pos+len);
                        // 尝试解码为 UTF-8 文本
                        let text = null;
                        try { text = new TextDecoder('utf-8', {fatal:true}).decode(slice); } catch {}
                        if (text !== null && text.length < 5000) {
                            fields['f'+fn] = text;
                        } else if (depth < 3 && len > 4) {
                            // 尝试递归解析为嵌套 protobuf
                            try {
                                const sub = parseProto(slice, depth + 1);
                                if (Object.keys(sub).length > 0) fields['f'+fn] = sub;
                            } catch {}
                        }
                        pos += len;
                    } else if (wt === 1) { pos += 8; }
                    else if (wt === 5) { pos += 4; }
                    else break;
                }
                return fields;
            }

            function parseMessage(buf) {
                const r = {}; let pos = 0;
                while (pos < buf.length) {
                    let tag; [tag, pos] = decodeVarint(buf, pos);
                    const fn = tag >> 3, wt = tag & 7;
                    if (fn === 0 || fn > 500) break;
                    if (wt === 0) { let v; [v, pos] = decodeVarintBig(buf, pos);
                        if (fn===3) r.server_id=v.toString(); else if (fn===4) r.created_at_us=v.toString();
                        else if (fn===5) r.order=v.toString(); else if (fn===7) r.sender_uid=v.toString();
                        else if (fn===6) r.type_code=Number(v); else if (fn===11) r.is_recalled=Number(v);
                        else if (fn===12) r.visible=Number(v);
                    } else if (wt === 2) { let len; [len, pos] = decodeVarint(buf, pos);
                        const slice = buf.slice(pos, pos+len);
                        if (fn===1) r.conv_id=new TextDecoder().decode(slice);
                        else if (fn===8) { try { r.content_json=new TextDecoder().decode(slice); } catch {} }
                        // Field 14: 发送者 sec_uid。群聊补全昵称/头像的唯一线索——
                        // IM 用户信息接口只认 sec_uid，不认 f7 的数字 uid。
                        else if (fn===14) { try { r.sender_sec_uid=new TextDecoder().decode(slice); } catch {} }
                        else if (fn===18) {
                            // Field 18: 引用/回复消息
                            // 结构: f1=被引用消息server_id, f2=JSON(content, nickname, refmsg_sec_uid, refmsg_content)
                            try {
                                const refProto = parseProto(slice, 0);
                                if (refProto.f1 && refProto.f2) {
                                    const refJson = JSON.parse(refProto.f2);
                                    r._ref_msg = {
                                        server_id: refProto.f1,
                                        content: refJson.content || '',
                                        nickname: refJson.nickname || '',
                                        sec_uid: refJson.refmsg_sec_uid || '',
                                        refmsg_content: refJson.refmsg_content || '',
                                    };
                                }
                            } catch {}
                        }
                        pos += len;
                    } else if (wt === 1) pos += 8; else if (wt === 5) pos += 4; else break;
                }
                return r;
            }

            function parseResponse(data) {
                const f6 = extractField(data, 6);
                if (!f6) return { msgs: [], hasMore: 0, nextTs: null };
                const f301 = extractField(f6, 301);
                if (!f301) return { msgs: [], hasMore: 0, nextTs: null };
                let pos = 0; const msgs = []; let nextTs = null, hasMore = 0;
                while (pos < f301.length) {
                    let tag; [tag, pos] = decodeVarint(f301, pos);
                    const fn = tag >> 3, wt = tag & 7;
                    if (wt === 0) { let v; [v, pos] = decodeVarintBig(f301, pos);
                        if (fn===2) nextTs=v.toString(); if (fn===3) hasMore=Number(v);
                    } else if (wt === 2) { let len; [len, pos] = decodeVarint(f301, pos);
                        if (fn===1) msgs.push(parseMessage(f301.slice(pos, pos+len)));
                        pos += len;
                    } else if (wt === 1) pos += 8; else if (wt === 5) pos += 4; else break;
                }
                return { msgs, nextTs, hasMore };
            }

            // ── API 调用 ──
            window.__imApi = {
                buildRequest, parseResponse,
                call: async function(convId, cursor, timestamp, retries = 3) {
                    for (let attempt = 0; attempt < retries; attempt++) {
                        try {
                            const result = await new Promise((resolve, reject) => {
                                const reqBody = buildRequest(convId, BigInt(cursor), BigInt(timestamp));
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
                fetchBatch: async function(convId, cursor, timestamp, maxPages) {
                    const allMsgs = [];
                    let ts = timestamp;
                    let hasMore = 1;
                    let consecutiveErrors = 0;
                    for (let i = 0; i < maxPages && hasMore; i++) {
                        try {
                            const r = await this.call(convId, cursor, ts);
                            if (r.status !== 200) {
                                console.log('[imApi] page ' + i + ': HTTP ' + r.status);
                                consecutiveErrors++;
                                if (consecutiveErrors >= 3) break;
                                await new Promise(r => setTimeout(r, 3000));
                                continue;
                            }
                            consecutiveErrors = 0;
                            const p = this.parseResponse(r.data);
                            if (!p.msgs || p.msgs.length === 0) break;
                            for (const m of p.msgs) allMsgs.push(m);
                            hasMore = p.hasMore;
                            ts = p.nextTs;
                            if (i % 10 === 9) await new Promise(r => setTimeout(r, 50));
                        } catch (e) {
                            console.log('[imApi] page ' + i + ' error: ' + e.message);
                            consecutiveErrors++;
                            if (consecutiveErrors >= 3) {
                                return { msgs: allMsgs, nextTs: ts, hasMore, error: e.message };
                            }
                            await new Promise(r => setTimeout(r, 3000));
                        }
                    }
                    return { msgs: allMsgs, nextTs: ts, hasMore };
                },
            };
        }