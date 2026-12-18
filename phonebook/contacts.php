<?php
/**
 * Webpagina met alle contacten uit het telefoonboek (alleen lezen).
 * http://192.168.0.7/phonebook/contacts.php
 */

declare(strict_types=1);

$cfg = require __DIR__ . '/common.php';   // config + netwerkcontrole

function h(?string $s): string {
    return htmlspecialchars((string)$s, ENT_QUOTES | ENT_HTML5, 'UTF-8');
}
function tel(string $n, array $rewrite): string {
    $n = preg_replace('/[^0-9+*#]/', '', $n);
    foreach ($rewrite as $re => $rep) { $n = preg_replace($re, $rep, $n); }
    return $n;
}
/** 0612345678 -> 06 1234 5678, 0118123456 -> 0118 123 456 (alleen voor weergave) */
function pretty(string $n): string {
    if (preg_match('/^06(\d{8})$/', $n, $m)) return '06 ' . substr($m[1], 0, 4) . ' ' . substr($m[1], 4);
    if (preg_match('/^0(\d{9})$/', $n)) return substr($n, 0, 4) . ' ' . substr($n, 4, 3) . ' ' . substr($n, 7);
    return $n;
}

$error = null;
$contacts = [];
$stats = ['google' => 0, 'manual' => 0, 'last_import' => null];
try {
    $pdo = db_connect($cfg);
    $contacts = $pdo->query('SELECT name, grp, office, mobile, other, source FROM contacts
                             WHERE active = 1 ORDER BY sort_order, grp, name')->fetchAll();
    $row = $pdo->query("SELECT SUM(source='google') g, SUM(source='manual') m,
                               MAX(CASE WHEN source='google' THEN updated_at END) li
                        FROM contacts WHERE active = 1")->fetch();
    $stats = ['google' => (int)$row['g'], 'manual' => (int)$row['m'], 'last_import' => $row['li']];
} catch (Throwable $e) {
    error_log('contacts.php: ' . $e->getMessage());
    $error = 'Database niet bereikbaar.';
}

// groeperen, met de volgorde van de eerste rij per groep (Intern eerst)
$groups = [];
foreach ($contacts as $c) { $groups[$c['grp']][] = $c; }
foreach ($groups as &$list) { usort($list, fn($a, $b) => strcasecmp($a['name'], $b['name'])); }
unset($list);

$rew   = $cfg['rewrite'] ?? [];
$title = $cfg['title'] ?? 'Telefoonboek';
$labels = ['office' => 'Werk', 'mobile' => 'Mobiel', 'other' => 'Thuis'];

header('Content-Type: text/html; charset=UTF-8');
header('Cache-Control: no-cache');
?>
<!DOCTYPE html>
<html lang="nl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title><?= h($title) ?></title>
<style>
  :root {
    --bg: #f6f5f2; --card: #ffffff; --ink: #1d1d1b; --muted: #6b6a66;
    --line: #e4e2dc; --accent: #2f6f5e; --tag: #ecebe6;
  }
  @media (prefers-color-scheme: dark) {
    :root { --bg: #161615; --card: #1f1f1d; --ink: #ecebe6; --muted: #9a9892;
            --line: #2e2e2b; --accent: #7cc4ad; --tag: #2a2a27; }
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--ink);
         font: 16px/1.45 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
  header { position: sticky; top: 0; background: var(--bg); padding: 20px 16px 12px;
           border-bottom: 1px solid var(--line); z-index: 1; }
  .wrap { max-width: 760px; margin: 0 auto; }
  h1 { font-size: 22px; margin: 0 0 4px; letter-spacing: -0.01em; }
  .meta { color: var(--muted); font-size: 13px; margin-bottom: 12px; }
  input[type=search] { width: 100%; padding: 11px 14px; font-size: 16px; color: var(--ink);
         background: var(--card); border: 1px solid var(--line); border-radius: 10px; outline: none; }
  input[type=search]:focus { border-color: var(--accent); }
  main { padding: 8px 16px 40px; }
  h2 { font-size: 13px; text-transform: uppercase; letter-spacing: .06em; color: var(--muted);
       margin: 24px 0 8px; font-weight: 600; }
  h2 span { font-weight: 400; }
  ul { list-style: none; margin: 0; padding: 0; background: var(--card);
       border: 1px solid var(--line); border-radius: 12px; overflow: hidden; }
  li { padding: 12px 14px; border-top: 1px solid var(--line); display: flex;
       justify-content: space-between; gap: 12px; align-items: baseline; flex-wrap: wrap; }
  li:first-child { border-top: 0; }
  .name { font-weight: 600; }
  .src { font-size: 11px; color: var(--muted); background: var(--tag); padding: 1px 6px;
         border-radius: 4px; margin-left: 6px; font-weight: 400; vertical-align: 1px; }
  .nums { display: flex; gap: 14px; flex-wrap: wrap; }
  .nums a { color: var(--accent); text-decoration: none; font-variant-numeric: tabular-nums; white-space: nowrap; }
  .nums a:hover { text-decoration: underline; }
  .nums small { color: var(--muted); margin-right: 4px; }
  .empty, .error { color: var(--muted); padding: 24px 0; text-align: center; }
  .error { color: #b3412e; }
  [hidden] { display: none !important; }
</style>
</head>
<body>
<header>
  <div class="wrap">
    <h1><?= h($title) ?></h1>
    <div class="meta">
      <?= count($contacts) ?> contacten
      (<?= $stats['google'] ?> uit Google, <?= $stats['manual'] ?> handmatig)<?php if ($stats['last_import']): ?>
      · laatste import <?= h(date('d-m-Y H:i', strtotime($stats['last_import']))) ?><?php endif; ?>
    </div>
    <input type="search" id="q" placeholder="Zoek op naam of nummer" autofocus autocomplete="off">
  </div>
</header>
<main class="wrap">
<?php if ($error): ?>
  <p class="error"><?= h($error) ?></p>
<?php elseif (!$contacts): ?>
  <p class="empty">Nog geen contacten.</p>
<?php else: ?>
  <?php foreach ($groups as $grp => $list): ?>
  <section class="group">
    <h2><?= h($grp) ?> <span>· <?= count($list) ?></span></h2>
    <ul>
      <?php foreach ($list as $c):
          $nums = [];
          foreach ($labels as $k => $label) {
              if (!empty($c[$k])) { $nums[] = [$label, tel($c[$k], $rew)]; }
          }
          $search = mb_strtolower($c['name'] . ' ' . implode(' ', array_column($nums, 1)));
      ?>
      <li data-s="<?= h($search) ?>">
        <span class="name"><?= h($c['name']) ?><?php if ($c['source'] === 'google'): ?><span class="src">Google</span><?php endif; ?></span>
        <span class="nums">
          <?php foreach ($nums as [$label, $n]): ?>
          <a href="tel:<?= h($n) ?>"><?php if (count($nums) > 1): ?><small><?= h($label) ?></small><?php endif; ?><?= h(pretty($n)) ?></a>
          <?php endforeach; ?>
        </span>
      </li>
      <?php endforeach; ?>
    </ul>
  </section>
  <?php endforeach; ?>
  <p class="empty" id="none" hidden>Niets gevonden.</p>
<?php endif; ?>
</main>
<script>
  const q = document.getElementById('q');
  const groups = [...document.querySelectorAll('.group')];
  const none = document.getElementById('none');
  q.addEventListener('input', () => {
    const t = q.value.trim().toLowerCase();
    const digits = t.replace(/[^0-9+]/g, '');
    let shown = 0;
    for (const g of groups) {
      let n = 0;
      for (const li of g.querySelectorAll('li')) {
        const s = li.dataset.s;
        const hit = !t || s.includes(t) || (digits.length > 2 && s.replace(/\s/g, '').includes(digits));
        li.hidden = !hit; if (hit) n++;
      }
      g.hidden = n === 0; shown += n;
    }
    if (none) none.hidden = shown > 0;
  });
</script>
</body>
</html>
