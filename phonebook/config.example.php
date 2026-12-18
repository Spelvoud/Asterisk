<?php
// Configuratie voor phonebook.php
return [
    'db_dsn'  => 'mysql:host=localhost;dbname=phonebook;charset=utf8mb4',
    'db_user' => 'phonebook',
    'db_pass' => 'wijzig-mij',

    'title'     => 'Telefoonboek Huijsman',
    'per_page'  => 32,   // Cisco: max. 32 regels per CiscoIPPhoneDirectory

    // Nummers herschrijven voor het kiezen (regex => vervanging), bv. +31 -> 0
    'rewrite' => ['/^\+31/' => '0', '/^0031/' => '0'],

    // Optioneel: alleen deze netwerken toelaten (leeg = iedereen)
    'allow_cidr' => ['192.168.0.0/24', '127.0.0.1/32', '::1/128'],
];
