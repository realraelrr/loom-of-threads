// Only the requested detail page is evidence. Never join replies by display order.
function visiblePost(root, location, target, account, profileSelector, issue) {
  const match = /^\/([A-Za-z0-9_]{1,15})\/status\/([0-9]{17,20})\/?$/.exec(location.pathname);
  if (location.origin !== 'https://x.com' || !match || match[2] !== target) return null;
  const profile = root.querySelector(profileSelector)?.getAttribute('href');
  if (profile?.toLowerCase() !== '/' + account.toLowerCase()) return null;
  const posts = [...root.querySelectorAll('main article:not(article article)')]
    .filter(el => !el.closest('[role="article"]') && !el.getAttribute('role'));
  if (posts.length !== 1) return null;
  const post = posts[0];
  const own = selector => [...post.querySelectorAll(selector)].filter(el => el.closest('article') === post);
  const author = match[1];
  const links = own('a[href]');
  const path = location.pathname.replace(/\/$/, '').toLowerCase();
  const authorLinks = links.filter(a => a.origin === location.origin && a.pathname.toLowerCase() === '/' + author.toLowerCase());
  if (!authorLinks.some(a => a.innerText.trim().toLowerCase() === '@' + author.toLowerCase())) return null;
  if (!links.some(a => a.origin === location.origin &&
    (a.pathname.toLowerCase() === path || a.pathname.toLowerCase().startsWith(path + '/')))) return null;

  const bodies = own('div[lang][dir="auto"]').filter(el => el.innerText.trim());
  if (bodies.length > 1) return null;
  const text = bodies[0]?.innerText.trim() || null;
  const urls = bodies[0] ? [...bodies[0].querySelectorAll('a[href]')]
    .filter(a => a.protocol === 'https:' && !a.username && !a.password)
    .map(a => ({url: a.href, display_url: a.innerText.trim()})) : [];
  const media = [];
  for (const img of own('img')) {
    const a = img.closest('a');
    if (!a || a.origin !== location.origin || !a.pathname.toLowerCase().startsWith(path + '/photo/')) continue;
    const url = img.currentSrc || img.src;
    if (!/^https:\/\/pbs\.twimg\.com\/media\/[A-Za-z0-9_.-]+(?:\?|$)/.test(url)) continue;
    if (!media.some(m => m.media_url_https === url)) media.push({type:'photo', media_url_https:url, id_str:null});
  }
  if (!text && !media.length) return null;
  // X Snowflake timestamps match the archived source timestamps to the second.
  const ms = Number(BigInt(target) >> 22n) + 1288834974657;
  if (ms > Date.now() + 60000) return null;
  const gap = (code, detail) => issue(code, target, detail);
  gap('unverified_reply_chain', '未核实父帖、连续回复及对话关系。');
  gap('unverified_reference_edges', '未核实引用和转发关系。');
  gap('visible_content_only', '仅保留页面可见正文与链接，长文、格式和编辑历史可能不完整。');
  gap('unverified_media', '只保留可确认属于原帖的可见配图，媒体完整性未核实。');
  gap('timestamp_from_status_id', '发布时间从帖子 ID 换算。');
  if (own('video').length || links.some(a => a.pathname.toLowerCase().startsWith(path + '/video/')))
    gap('missing_video_variants', '未取得视频文件。');
  return {id_str:target, user:{screen_name:author}, created_at:new Date(ms).toISOString(),
    full_text:text, entities:{urls}, extended_entities:{media}};
}
