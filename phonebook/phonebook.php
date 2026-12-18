<?php
/**
 * XML-telefoonboek voor Cisco (CiscoIPPhone*) en Yealink (YealinkIPPhone*) uit MariaDB.
 *
 * Cisco   : http://192.168.0.7/phonebook/phonebook.php?type=cisco
 *           -> menu met Zoeken / Alle contacten / groepen, paginering per 32
 * Yealink : http://192.168.0.7/phonebook/phonebook.php?type=yealink
 *           optioneel &group=Intern, &q=zoekterm, &format=book (menu per groep)
 * Gigaset : N510/N720 IP PRO, online directory met server-URL
 *           http://192.168.0.7/phonebook/phonebook.php (de basis voegt ?command=get_list&... toe)
 * Zonder type= wordt het toestel herkend aan de User-Agent.
 */

declare(strict_types=1);

$cfg = require __DIR__ . '/common.php';   // config + netwerkcontrole

// ---------- type bepalen ----------
$type = strtolower($_GET['type'] ?? '');
if (isset($_GET['command'])) {
    // Gigaset N510/N720 IP PRO: ...?command=get_list&type=pb&ln=B*&first=1&count=16
    $type = 'gigaset';
} elseif ($type !== 'cisco' && $type !== 'yealink') {
    $ua = $_SERVER['HTTP_USER_AGENT'] ?? '';
    $type = stripos($ua, 'yealink') !== false ? 'yealink' : 'cisco';
}

// ---------- helpers ----------
function x(string $s): string {
    return htmlspecialchars($s, ENT_XML1 | ENT_QUOTES, 'UTF-8');
}
function dialable(?string $n, array $rewrite): string {
    $n = preg_replace('/[^0-9+*#]/', '', (string)$n);
    foreach ($rewrite as $re => $rep) { $n = preg_replace($re, $rep, $n); }
    return $n;
}
function self_url(array $params): string {
    $scheme = (!empty($_SERVER['HTTPS']) && $_SERVER['HTTPS'] !== 'off') ? 'https' : 'http';
    $host   = $_SERVER['HTTP_HOST'] ?? '192.168.0.7';
    $path   = strtok($_SERVER['REQUEST_URI'] ?? '/phonebook.php', '?');
    return $scheme . '://' . $host . $path . '?' . http_build_query($params);
}
function send_xml(string $xml, string $type): void {
    if ($type === 'cisco') {
        // oudere Cisco's (7975) zijn het veiligst met ISO-8859-1
        $xml = '<?xml version="1.0" encoding="ISO-8859-1"?>' . "\n" .
               iconv('UTF-8', 'ISO-8859-1//TRANSLIT', $xml);
        header('Content-Type: text/xml; charset=ISO-8859-1');
    } else {
        $xml = '<?xml version="1.0" encoding="UTF-8"?>' . "\n" . $xml;
        header('Content-Type: text/xml; charset=UTF-8');
    }
    header('Cache-Control: no-cache');
    header('Connection: close');
    header('Content-Length: ' . strlen($xml));
    echo $xml;
    exit;
}
function fail(string $msg, string $type): void {
    if ($type === 'cisco') {
        send_xml('<CiscoIPPhoneText><Title>Telefoonboek</Title><Text>' . x($msg) . '</Text></CiscoIPPhoneText>', $type);
    }
    if ($type === 'gigaset') {
        error_log('phonebook (gigaset): ' . $msg);
        send_xml('<list response="get_list" type="pb" total="0" first="0" last="0"/>', $type);
    }
    send_xml('<YealinkIPPhoneDirectory><Title>Fout</Title><DirectoryEntry><Name>' . x($msg) .
             '</Name><Telephone></Telephone></DirectoryEntry></YealinkIPPhoneDirectory>', $type);
}

// ---------- database ----------
try {
    $pdo = db_connect($cfg);
} catch (Throwable $e) {
    error_log('phonebook: DB-verbinding mislukt: ' . $e->getMessage());
    fail('Database niet bereikbaar', $type);
}

function fetch_contacts(PDO $pdo, ?string $group, ?string $q): array {
    $sql = 'SELECT name, grp, office, mobile, other FROM contacts WHERE active = 1';
    $args = [];
    if ($group !== null && $group !== '') { $sql .= ' AND grp = ?'; $args[] = $group; }
    if ($q !== null && $q !== '') {
        $sql .= ' AND (name LIKE ? OR office LIKE ? OR mobile LIKE ? OR other LIKE ?)';
        $like = '%' . str_replace(['\\', '%', '_'], ['\\\\', '\\%', '\\_'], $q) . '%';
        array_push($args, $like, $like, $like, $like);
    }
    $sql .= ' ORDER BY grp, sort_order, name';
    $st = $pdo->prepare($sql);
    $st->execute($args);
    return $st->fetchAll();
}
function fetch_groups(PDO $pdo): array {
    return $pdo->query('SELECT grp, MIN(sort_order) s FROM contacts WHERE active = 1
                        GROUP BY grp ORDER BY s, grp')->fetchAll(PDO::FETCH_COLUMN);
}
/** Lijst van [label, nummer] per contact */
function numbers(array $c, array $rewrite): array {
    $out = [];
    foreach (['office' => 'Werk', 'mobile' => 'Mobiel', 'other' => 'Thuis'] as $k => $label) {
        $n = dialable($c[$k] ?? '', $rewrite);
        if ($n !== '') $out[] = [$label, $n];
    }
    return $out;
}

$group  = isset($_GET['group']) ? trim((string)$_GET['group']) : null;
$q      = isset($_GET['q']) ? trim((string)$_GET['q']) : null;
if ($q === '#SEARCH') $q = null;           // Yealink placeholder zonder invoer
$action = $_GET['action'] ?? '';
$title  = $cfg['title'] ?? 'Telefoonboek';
$rew    = $cfg['rewrite'] ?? [];

// ======================================================================
// GIGASET (N510 / N720 IP PRO, XML online directory)
// ======================================================================
if ($type === 'gigaset') {
    $gtype = preg_replace('/[^a-z]/', '', strtolower((string)($_GET['type'] ?? 'pb'))) ?: 'pb';
    $first = max(1, (int)($_GET['first'] ?? 1));
    $count = max(1, min(100, (int)($_GET['count'] ?? 16)));
    $empty = '<list response="get_list" type="' . x($gtype) . '" total="0" first="0" last="0"/>';
    if ($gtype === 'yp') send_xml($empty, $type);      // geen gouden gids

    /** Gigaset-patroon (A*, *, leeg) -> null (= alles) of regex */
    $pat = function (?string $v): ?string {
        $v = trim((string)$v);
        if ($v === '' || trim($v, '*') === '') return null;
        $parts = array_map(fn($p) => preg_quote($p, '/'), explode('*', $v));
        return '/^' . implode('.*', $parts) . (str_ends_with($v, '*') ? '' : '$') . '/iu';
    };
    $digits = fn(string $n) => preg_replace('/\D/', '', dialable($n, $rew));

    $pLn = $pat($_GET['ln'] ?? null);
    $pFn = $pat($_GET['fn'] ?? null);
    $hm  = trim((string)($_GET['hm'] ?? ''), " *");
    $hmD = $hm !== '' ? $digits($hm) : '';

    $hits = [];
    foreach (fetch_contacts($pdo, null, null) as $c) {
        $nums = [];
        foreach (['office', 'mobile', 'other'] as $k) {
            if (!empty($c[$k])) $nums[$k] = dialable($c[$k], $rew);
        }
        if (!$nums) continue;
        // namen: elk woord van de naam mag het begin zijn (Oma Huisman matcht op O* en H*)
        $words = preg_split('/\s+/u', $c['name']);
        $starts = [];
        for ($i = 0; $i < count($words); $i++) $starts[] = implode(' ', array_slice($words, $i));
        $nameOk = function (?string $re) use ($starts) {
            if ($re === null) return true;
            foreach ($starts as $s) { if (preg_match($re, $s)) return true; }
            return false;
        };
        if (!$nameOk($pLn) || !$nameOk($pFn)) continue;
        if ($hmD !== '') {
            $match = false;
            foreach ($nums as $n) {
                $d = $digits($n);
                // exact, of gelijk op de laatste 9 cijfers (06.. vs 316..)
                if ($d === $hmD || (strlen($d) >= 9 && strlen($hmD) >= 9 && substr($d, -9) === substr($hmD, -9))) {
                    $match = true; break;
                }
            }
            if (!$match) continue;
        }
        $hits[] = [$c['name'], $nums];
    }
    usort($hits, fn($a, $b) => strcasecmp($a[0], $b[0]));

    $total = count($hits);
    if ($total === 0 || $first > $total) send_xml(str_replace('total="0"', 'total="' . $total . '"', $empty), $type);
    $page = array_slice($hits, $first - 1, $count);
    $last = $first + count($page) - 1;

    $xml = '<list response="get_list" type="' . x($gtype) . '" total="' . $total
         . '" first="' . $first . '" last="' . $last . '" reqid="' . x((string)($_GET['reqid'] ?? '1')) . '">';
    foreach ($page as [$name, $nums]) {
        $xml .= '<entry><ln>' . x($name) . '</ln>';
        // hm = vast/thuis, bp = werk, mb = mobiel; alleen een toestelnummer komt in hm
        $home = $nums['other'] ?? null;
        $work = $nums['office'] ?? null;
        if ($home === null && $work !== null) { $home = $work; $work = null; }
        if ($home !== null) $xml .= '<hm>' . x($home) . '</hm>';
        if ($work !== null) $xml .= '<bp>' . x($work) . '</bp>';
        if (isset($nums['mobile'])) $xml .= '<mb>' . x($nums['mobile']) . '</mb>';
        $xml .= '</entry>';
    }
    $xml .= '</list>';
    send_xml($xml, $type);
}

// ======================================================================
// YEALINK
// ======================================================================
if ($type === 'yealink') {
    $contacts = fetch_contacts($pdo, $group, $q);

    if (($_GET['format'] ?? '') === 'book') {
        // Nieuwer formaat: groepen als menu's
        $byGroup = [];
        foreach ($contacts as $c) $byGroup[$c['grp']][] = $c;
        $xml = '<YealinkIPPhoneBook><Title>' . x($title) . '</Title>';
        foreach ($byGroup as $g => $list) {
            $xml .= '<Menu Name="' . x($g) . '">';
            foreach ($list as $c) {
                $nums = array_column(numbers($c, $rew), 1);
                $xml .= '<Unit Name="' . x($c['name']) . '"'
                      . ' Phone1="' . x($nums[0] ?? '') . '"'
                      . ' Phone2="' . x($nums[1] ?? '') . '"'
                      . ' Phone3="' . x($nums[2] ?? '') . '"'
                      . ' default_photo="Resource:"/>';
            }
            $xml .= '</Menu>';
        }
        $xml .= '</YealinkIPPhoneBook>';
        send_xml($xml, $type);
    }

    $xml = '<YealinkIPPhoneDirectory><Title>' . x($group ?: $title) . '</Title>';
    foreach ($contacts as $c) {
        $nums = numbers($c, $rew);
        if (!$nums) continue;
        $xml .= '<DirectoryEntry><Name>' . x($c['name']) . '</Name>';
        foreach ($nums as [$label, $n]) {
            $xml .= '<Telephone label="' . x($label) . '">' . x($n) . '</Telephone>';
        }
        $xml .= '</DirectoryEntry>';
    }
    $xml .= '</YealinkIPPhoneDirectory>';
    send_xml($xml, $type);
}

// ======================================================================
// CISCO
// ======================================================================
$base = ['type' => 'cisco'];

// Startmenu
if ($action === '') {
    $xml = '<CiscoIPPhoneMenu><Title>' . x($title) . '</Title><Prompt>Kies een optie</Prompt>';
    $xml .= '<MenuItem><Name>Zoeken</Name><URL>' . x(self_url($base + ['action' => 'search'])) . '</URL></MenuItem>';
    $xml .= '<MenuItem><Name>Alle contacten</Name><URL>' . x(self_url($base + ['action' => 'list'])) . '</URL></MenuItem>';
    foreach (fetch_groups($pdo) as $g) {
        $xml .= '<MenuItem><Name>' . x($g) . '</Name><URL>'
              . x(self_url($base + ['action' => 'list', 'group' => $g])) . '</URL></MenuItem>';
    }
    $xml .= '</CiscoIPPhoneMenu>';
    send_xml($xml, $type);
}

// Zoekscherm
if ($action === 'search') {
    $xml = '<CiscoIPPhoneInput><Title>Zoeken</Title><Prompt>Naam of nummer</Prompt>'
         . '<URL>' . x(self_url($base + ['action' => 'list'])) . '</URL>'
         . '<InputItem><DisplayName>Zoek</DisplayName><QueryStringParam>q</QueryStringParam>'
         . '<DefaultValue></DefaultValue><InputFlags>A</InputFlags></InputItem>'
         . '</CiscoIPPhoneInput>';
    send_xml($xml, $type);
}

// Lijst (met paginering)
$rows = [];
foreach (fetch_contacts($pdo, $group, $q) as $c) {
    $nums = numbers($c, $rew);
    foreach ($nums as [$label, $n]) {
        $name = count($nums) > 1 ? $c['name'] . ' (' . $label . ')' : $c['name'];
        $rows[] = [mb_substr($name, 0, 32), $n];
    }
}
if (!$rows) fail($q ? 'Niets gevonden voor "' . $q . '"' : 'Geen contacten', $type);

$per   = max(1, min(32, (int)($cfg['per_page'] ?? 32)));
$pages = (int)ceil(count($rows) / $per);
$page  = max(1, min($pages, (int)($_GET['page'] ?? 1)));
$slice = array_slice($rows, ($page - 1) * $per, $per);

$hdr = $q ? 'Zoek: ' . $q : ($group ?: 'Alle contacten');
$xml = '<CiscoIPPhoneDirectory><Title>' . x(mb_substr($hdr, 0, 32)) . '</Title>'
     . '<Prompt>' . x("Pagina $page van $pages") . '</Prompt>';
foreach ($slice as [$name, $n]) {
    $xml .= '<DirectoryEntry><Name>' . x($name) . '</Name><Telephone>' . x($n) . '</Telephone></DirectoryEntry>';
}
$pos = 1;
$xml .= '<SoftKeyItem><Name>Bellen</Name><URL>SoftKey:Dial</URL><Position>' . $pos++ . '</Position></SoftKeyItem>';
$xml .= '<SoftKeyItem><Name>Wijzig</Name><URL>SoftKey:EditDial</URL><Position>' . $pos++ . '</Position></SoftKeyItem>';
$params = $base + ['action' => 'list'] + array_filter(['group' => $group, 'q' => $q], fn($v) => $v !== null && $v !== '');
if ($page < $pages) {
    $xml .= '<SoftKeyItem><Name>Volgende</Name><URL>' . x(self_url($params + ['page' => $page + 1]))
          . '</URL><Position>' . $pos++ . '</Position></SoftKeyItem>';
}
if ($page > 1) {
    $xml .= '<SoftKeyItem><Name>Vorige</Name><URL>' . x(self_url($params + ['page' => $page - 1]))
          . '</URL><Position>' . $pos++ . '</Position></SoftKeyItem>';
}
$xml .= '<SoftKeyItem><Name>Terug</Name><URL>SoftKey:Exit</URL><Position>' . $pos++ . '</Position></SoftKeyItem>';
$xml .= '</CiscoIPPhoneDirectory>';
send_xml($xml, $type);
