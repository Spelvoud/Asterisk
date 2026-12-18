<?php
/**
 * XML-telefoonboek voor Cisco (CiscoIPPhone*) en Yealink (YealinkIPPhone*) uit MariaDB.
 *
 * Cisco   : http://192.168.0.7/phonebook/phonebook.php?type=cisco
 *           -> menu met Zoeken / Alle contacten / groepen, paginering per 32
 * Yealink : http://192.168.0.7/phonebook/phonebook.php?type=yealink
 *           optioneel &group=Intern, &q=zoekterm, &format=book (menu per groep)
 * Zonder type= wordt het toestel herkend aan de User-Agent.
 */

declare(strict_types=1);

$cfg = require __DIR__ . '/config.php';

// ---------- toegang ----------
function ip_in_cidr(string $ip, string $cidr): bool {
    // IPv4-adres in IPv6-notatie (::ffff:192.168.0.10) terugbrengen naar IPv4
    if (stripos($ip, '::ffff:') === 0 && filter_var(substr($ip, 7), FILTER_VALIDATE_IP, FILTER_FLAG_IPV4)) {
        $ip = substr($ip, 7);
    }
    [$net, $bits] = array_pad(explode('/', $cidr, 2), 2, null);
    $ipB = @inet_pton($ip); $netB = @inet_pton($net);
    if ($ipB === false || $netB === false || strlen($ipB) !== strlen($netB)) return false;
    $bits = $bits === null ? strlen($ipB) * 8 : (int)$bits;
    $full = intdiv($bits, 8); $rest = $bits % 8;
    if (strncmp($ipB, $netB, $full) !== 0) return false;
    if ($rest === 0) return true;
    $mask = chr((0xFF << (8 - $rest)) & 0xFF);
    return (($ipB[$full] & $mask) === ($netB[$full] & $mask));
}
if (!empty($cfg['allow_cidr'])) {
    $remote = $_SERVER['REMOTE_ADDR'] ?? '127.0.0.1';
    $ok = false;
    foreach ($cfg['allow_cidr'] as $c) { if (ip_in_cidr($remote, $c)) { $ok = true; break; } }
    if (!$ok) { http_response_code(403); exit('Forbidden'); }
}

// ---------- type bepalen ----------
$type = strtolower($_GET['type'] ?? '');
if ($type !== 'cisco' && $type !== 'yealink') {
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
    send_xml('<YealinkIPPhoneDirectory><Title>Fout</Title><DirectoryEntry><Name>' . x($msg) .
             '</Name><Telephone></Telephone></DirectoryEntry></YealinkIPPhoneDirectory>', $type);
}

// ---------- database ----------
try {
    $pdo = new PDO($cfg['db_dsn'], $cfg['db_user'] ?? null, $cfg['db_pass'] ?? null, [
        PDO::ATTR_ERRMODE            => PDO::ERRMODE_EXCEPTION,
        PDO::ATTR_DEFAULT_FETCH_MODE => PDO::FETCH_ASSOC,
    ]);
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
