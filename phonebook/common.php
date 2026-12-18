<?php
/** Gedeelde code voor phonebook.php en contacts.php: config en netwerkcontrole. */

declare(strict_types=1);

$cfg = require __DIR__ . '/config.php';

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

function db_connect(array $cfg): PDO {
    return new PDO($cfg['db_dsn'], $cfg['db_user'] ?? null, $cfg['db_pass'] ?? null, [
        PDO::ATTR_ERRMODE            => PDO::ERRMODE_EXCEPTION,
        PDO::ATTR_DEFAULT_FETCH_MODE => PDO::FETCH_ASSOC,
    ]);
}
return $cfg;
