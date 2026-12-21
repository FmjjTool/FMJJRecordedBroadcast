(args) => {
            const normalize = s => (s || '').replace(/[\\s\\u00a0]+/g, ' ').trim();
            const target = normalize(args.name);
            const convId = args.conv_id || '';
            const out = {candidates: {}, keys: []};

            function shortFields(obj, depth) {
                const found = {};
                if (!obj || typeof obj !== 'object' || depth > 2) return found;
                for (const k of Object.keys(obj)) {
                    if (!/short/i.test(k)) continue;
                    const v = obj[k];
                    if (typeof v === 'number' || typeof v === 'bigint' || (typeof v === 'string' && /^\\d{3,}$/.test(v))) {
                        if (String(Number(v)) !== '0') found[k] = String(v);
                    }
                }
                return found;
            }

            function conversationOf(node) {
                const names = Object.getOwnPropertyNames(node);
                for (const n of names) {
                    if (n.indexOf('__reactFiber$') !== 0) continue;
                    let f = node[n];
                    for (let dep = 0; dep < 12 && f; dep++) {
                        const mp = f.memoizedProps;
                        if (mp && mp.conversation && typeof mp.conversation === 'object') {
                            return mp.conversation;
                        }
                        f = f.return;
                    }
                }
                return null;
            }

            function accept(conv, label) {
                if (!conv) return;
                out.keys.push(...Object.keys(conv).filter(k => /short/i.test(k)));
                const fields = shortFields(conv, 0);
                for (const [k, v] of Object.entries(fields)) {
                    const key = label + ':' + k;
                    out.candidates[key] = v;
                }
                // 常见嵌套：conversation.conversationInfo / .info
                for (const sub of ['conversationInfo', 'info', 'baseInfo']) {
                    if (conv[sub] && typeof conv[sub] === 'object') {
                        const nested = shortFields(conv[sub], 1);
                        for (const [k, v] of Object.entries(nested)) {
                            out.candidates[label + ':' + sub + '.' + k] = v;
                        }
                    }
                }
            }

            // 1) 会话列表行
            const rows = document.querySelectorAll('[data-e2e="conversation-item"], div[class*="conversationConversationItemwrapper"]');
            for (const row of rows) {
                const titleEl = row.querySelector('div[class*="conversationConversationItemtitle"]');
                const title = normalize(titleEl && titleEl.textContent);
                const conv = conversationOf(row);
                const rowConvId = conv && (conv.conversationId || conv.conversation_id || '');
                if (title === target || (convId && String(rowConvId) === convId)) {
                    accept(conv, 'row');
                }
            }

            // 2) conversationStore（当前会话优先）
            const cs = window.conversationStore;
            if (cs) {
                const cur = cs.curConversation;
                if (cur && typeof cur === 'object') accept(cur, 'store.cur');
                for (const k of Object.keys(cs)) {
                    const v = cs[k];
                    if (!v || typeof v !== 'object') continue;
                    if (v instanceof Map || v instanceof Set) continue;
                    try {
                        if (typeof v.forEach === 'function') continue;
                    } catch (e) {}
                    if (v.conversationId === convId) accept(v, 'store.' + k);
                    // {id: conversation} 形式的表
                    for (const sk of Object.keys(v)) {
                        const sv = v[sk];
                        if (sv && typeof sv === 'object' &&
                            (sk === convId || String(sv.conversationId || sv.id || '') === convId ||
                             normalize(sv.name) === target)) {
                            accept(sv, 'store.' + k + '[]');
                        }
                    }
                }
            }
            return out;
        }