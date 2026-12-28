function readCollection(profile, collection) {
  const login = /\/i\/flow\/login/.test(location.pathname) || !!document.querySelector('input[autocomplete="username"]');
  const accountPath = document.querySelector('a[data-testid="AppTabBar_Profile_Link"], nav a[aria-label="个人资料"], nav a[aria-label="Profile"]')?.getAttribute('href');
  const account = accountPath?.replace(/^\//, '').replace(/\/$/, '') ?? null;
  const expected = profile.toLowerCase();
  const pathname = location.pathname.replace(/\/$/, '').toLowerCase();
  const route = location.hostname === 'x.com' && (collection === 'likes'
    ? [ '/' + expected + '/likes', '/i/history/likes' ].includes(pathname)
    : collection === 'reposts' && pathname === '/' + expected + '/reposts');
  // X history and repost lists expose viewer actions as pressed buttons.
  // Only the outer permalink identifies this row. Quoted links are unrelated.
  function currentRows(root, collection, issues) {
    const rows = [];
    if (root.querySelector('article[data-testid="tweet"]')) return rows;
    for (const el of root.querySelectorAll('main section li > [role="article"]')) {
      const href = el.querySelector(':scope > a[href*="/status/"]')?.getAttribute('href');
      const match = /^\/([a-zA-Z0-9_]{1,15})\/status\/(\d+)\/?$/.exec(href || '');
      if (!match) { issues.push('unresolved_permalink'); continue; }
      const controls = [...el.querySelectorAll('button[aria-pressed]')]
        .filter(b => b.closest('[role="article"]') === el);
      function flagFor(pattern) {
        const buttons = controls.filter(b => pattern.test(b.getAttribute('aria-label') || ''));
        if (buttons.length !== 1) return null;
        const state = buttons[0].getAttribute('aria-pressed');
        return state === 'true' ? true : state === 'false' ? false : null;
      }
      const favorited = flagFor(/(?:。|^)(?:已)?点赞$|(?:^|[. ])(?:Like|Liked|Unlike)$/i);
      const retweeted = flagFor(/(?:。|^)(?:已)?转帖$|(?:^|[. ])(?:Repost|Reposted|Undo repost)$/i);
      const flag = collection === 'likes' ? favorited : retweeted;
      if (flag === null) { issues.push('unresolved_viewer_action'); continue; }
      rows.push({id: match[2], event_id: null, actor_id: null, actor_handle: null,
        author_id: null, author_handle: match[1], favorited, retweeted,
        promoted: null, selected: flag === true, social_context_present: null});
    }
    return rows;
  }
  const rows = [], issues = [];
  if (route && account?.toLowerCase() === expected && !login) {
    rows.push(...currentRows(document, collection, issues));
  }
  for (const el of document.querySelectorAll('[data-testid="primaryColumn"] section[role="region"] article[data-testid="tweet"]')) {
    let fiber = el[Object.keys(el).find(k => k.startsWith('__reactFiber$'))];
    let props;
    for (let depth = 0; depth < 64 && fiber; depth++, fiber = fiber.return) {
      if (fiber.memoizedProps?.tweet?.id_str) { props = fiber.memoizedProps; break; }
    }
    if (!props) { issues.push('unresolved_tweet_element'); continue; }
    const t = props.tweet;
    if (typeof t.id_str !== 'string' || !/^\d+$/.test(t.id_str)) { issues.push('invalid_id'); continue; }
    const wrapped = collection === 'reposts' && t.retweeted_status != null;
    const source = wrapped ? t.retweeted_status : t;
    if (typeof source.id_str !== 'string' || !/^\d+$/.test(source.id_str)) { issues.push('invalid_reposted_source_id'); continue; }
    const actorMatches = !wrapped || (typeof t.user?.screen_name === 'string' && t.user.screen_name.toLowerCase() === expected);
    if (!actorMatches) issues.push('repost_actor_mismatch');
    // These are the logged-in viewer's explicit action flags, not a text or
    // author-name inference. Social-context schemas vary and are not guessed.
    const promoted = !!props.promotedContent;
    const flag = collection === 'likes' ? t.favorited : t.retweeted;
    const selected = !promoted && actorMatches && flag === true;
    if (!promoted && collection === 'likes' && typeof flag !== 'boolean') issues.push('missing_liked_state');
    if (!promoted && collection === 'reposts' && typeof flag !== 'boolean') issues.push('missing_reposted_state');
    rows.push({id: source.id_str, event_id: wrapped ? t.id_str : null,
      actor_id: wrapped ? t.user?.id_str ?? null : null,
      actor_handle: wrapped ? t.user?.screen_name ?? null : null,
      author_id: source.user?.id_str ?? null,
      author_handle: source.user?.screen_name ?? null, favorited: t.favorited ?? null,
      retweeted: t.retweeted ?? null, promoted, selected,
      social_context_present: props.socialContext != null});
  }
  const pageState = login ? 'login_required' : !route ? 'wrong_route'
    : !account ? 'unresolved_account' : account.toLowerCase() !== expected ? 'wrong_account'
    : rows.length ? 'content' : 'unresolved';
  return {schema_version: 1, observed_at: new Date().toISOString(), page_url: location.href,
    profile: account, collection, page_state: pageState, rows, issues,
    visible_ids: rows.map(r => r.id), selected_ids: rows.filter(r => r.selected).map(r => r.id),
    coverage: 'observed_only'};
}
