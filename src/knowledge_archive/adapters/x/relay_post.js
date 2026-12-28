// Translate the current X Relay record associated with a visible DOM post into
// Loom's existing tweet shape. Only this article, its author and its explicit
// media/reference children are read; no network requests or arbitrary store scan.
function relayPost(el, issue) {
  let fiber = el[Object.keys(el).find(k => k.startsWith('__reactFiber$'))];
  let id, store;
  for (let i = 0; fiber && i < 200; i++, fiber = fiber.return) {
    id ||= fiber.memoizedProps?.tweet?.__id;
    for (let dep = fiber.dependencies?.firstContext; dep; dep = dep.next) {
      const env = dep.memoizedValue?.environment || dep.memoizedValue?.relayEnvironment || dep.memoizedValue;
      if (typeof env?.getStore === 'function') store ||= env.getStore()?.getSource?.();
    }
    if (id && store) break;
  }
  if (!id || !store) return null;
  const resolve = v => v?.__ref ? store.get(v.__ref) : v?.__refs ? v.__refs.map(k => store.get(k)) : v;
  const plain = (v, depth = 0) => {
    v = resolve(v);
    if (v == null || typeof v !== 'object') return v ?? null;
    if (depth > 12) return null;
    if (Array.isArray(v)) return v.map(x => plain(x, depth + 1));
    return Object.fromEntries(Object.entries(v).filter(([k]) =>
      k === '__typename' || (!k.startsWith('__') && !k.startsWith('$r:'))
    ).map(([k, x]) => [k, plain(x, depth + 1)]));
  };
  const result = v => resolve(resolve(v)?.result);
  const root = store.get(id);
  const target = root?.rest_id;
  if (!/^\d+$/.test(target || '') || ![...el.querySelectorAll('a[href]')].some(a =>
    a.closest('article') === el && new RegExp('/status/' + target + '(?:/|$)').test(a.pathname) && a.origin === location.origin
  )) return null;
  function convert(t, nested = false) {
    const tid = t?.rest_id, d = resolve(t?.details), l = resolve(t?.legacy);
    if (!/^\d+$/.test(tid || '') || !d || !l) return null;
    const u = result(resolve(t.core)?.user_results), uc = resolve(u?.core);
    const note = plain(result(resolve(t.note_tweet)?.note_tweet_results));
    if (note?.richtext) note.richtext_tags = note.richtext.richtext_tags || [];
    const art = plain(result(resolve(t.article)?.article_results));
    const variants = list => (list || []).map(v => ({...v, bitrate: v.bitrate ?? v.bit_rate}));
    const article = art && {
      title: art.title, cover_media: art.cover_media_results?.result,
      media_entities: (art.media_entities || []).map(m => ({
        ...m, media_info: {...m.media_info, variants: variants(m.media_info?.variants)}
      })),
      content_state: art.content_state && {
        blocks: (art.content_state.blocks || []).map(b => ({
          text: b.text, type: b.type, entityRanges: b.entity_ranges, inlineStyleRanges: b.inline_style_ranges
        })),
        entityMap: (art.content_state.entity_map || []).map(e => ({
          key: e.key, value: {...e.value, data: {...e.value?.data,
            tweetId: e.value?.data?.tweet_id,
            mediaItems: (e.value?.data?.media_items || []).map(item => ({mediaId: item.media_id}))
          }}
        }))
      }
    };
    const relation = (v, kind) => {
      if (v === null) return null;
      const r = result(v), p = r?.rest_id ? r : resolve(r?.tweet);
      if (!/^\d+$/.test(p?.rest_id || '')) {
        issue('unverified_' + kind + '_reference', tid, 'Current X did not expose the explicit relation ID.');
        return null;
      }
      return p;
    };
    const reply = relation(t.reply_to_results, 'reply'), quote = relation(t.quoted_tweet_results, 'quote');
    const repost = relation(l.retweeted_status_results, 'repost');
    if (!/^\d+$/.test(l.conversation_id_str || '')) issue('unverified_reply_chain', tid, 'Missing conversation identity.');
    const media = plain(t.media_entities2);
    if (!Array.isArray(media) || media.some(m => !m?.type || !m.media_url_https))
      issue('unverified_media', tid, 'Missing media selection or media URL.');
    const attachments = Array.isArray(media) ? media : [];
    for (const m of attachments) {
      if (m?.video_info?.variants) m.video_info.variants = variants(m.video_info.variants);
    }
    return {
      id_str: tid, user: {id_str: u?.rest_id, name: uc?.name, screen_name: uc?.screen_name},
      created_at: Number.isFinite(d.created_at_ms) ? new Date(d.created_at_ms).toISOString() : null,
      conversation_id_str: l.conversation_id_str, in_reply_to_status_id_str: reply?.rest_id,
      in_reply_to_user_id_str: result(t.reply_to_user_results)?.rest_id,
      quoted_status_id_str: quote?.rest_id, retweeted_status_id_str: repost?.rest_id,
      quoted_status: !nested && quote ? convert(quote, true) : null,
      retweeted_status: !nested && repost ? convert(repost, true) : null,
      full_text: d.full_text, display_text_range: plain(d.display_text_range),
      note_tweet: note, article, entities: {urls: plain(t.url_entities) || []},
      extended_entities: {media: attachments.filter(m => m && m.type && m.media_url_https)},
      edit_control: plain(t.edit_control)
    };
  }
  return convert(root);
}
