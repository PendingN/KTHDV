<?php
declare(strict_types=1);
require dirname(__DIR__) . '/common.php';

function converted(string $amount, string $rate, string $unit): string {
    $scale = SCALES[$unit];
    $half = $scale === 0 ? '0.5' : '0.' . str_repeat('0', $scale) . '5';
    return bcadd(bcmul($amount, $rate, 26), $half, $scale);
}

function normalize_payload($value) {
    if (!is_array($value) || $value === []) return $value;
    $isList = array_keys($value) === range(0, count($value) - 1);
    if ($isList) return array_map('normalize_payload', $value);
    ksort($value);
    foreach ($value as $k => $v) $value[$k] = normalize_payload($v);
    return $value;
}

function payload_hash(array $payload): string {
    return hash('sha256', json_encode(normalize_payload($payload), JSON_UNESCAPED_UNICODE | JSON_THROW_ON_ERROR));
}

function with_idempotency(PDO $db, string $scope, array $payload, callable $work): array {
    $key = header_value('Idempotency-Key');
    if ($key === '') return $work();
    check(mb_strlen($key) <= 128, 'Idempotency-Key không hợp lệ', 422);
    $requestHash = payload_hash($payload);

    $existing = sql($db, 'SELECT request_hash,status_code,response_json FROM fx_idempotency WHERE scope=? AND request_key=?', [$scope, $key])->fetch();
    if ($existing) {
        check(hash_equals($existing['request_hash'], $requestHash), 'Idempotency-Key đã được dùng cho dữ liệu khác', 409);
        return [
            'status' => (int)$existing['status_code'],
            'data' => json_decode($existing['response_json'], true, 512, JSON_THROW_ON_ERROR),
        ];
    }

    $out = $work();
    if (is_array($out) && array_key_exists('data', $out) && is_int($out['status'] ?? null)) {
        $status = $out['status'];
        $data = $out['data'];
    } else {
        $status = 200;
        $data = $out;
    }

    $encoded = json_encode($data, JSON_UNESCAPED_UNICODE | JSON_THROW_ON_ERROR);
    try {
        sql(
            $db,
            'INSERT INTO fx_idempotency(scope,request_key,request_hash,status_code,response_json) VALUES(?,?,?,?,?)',
            [$scope, $key, $requestHash, $status, $encoded],
        );
    } catch (PDOException $e) {
        if ($e->getCode() === '23000' || ($e->errorInfo[0] ?? '') === '23000') {
            $raced = sql($db, 'SELECT request_hash,status_code,response_json FROM fx_idempotency WHERE scope=? AND request_key=?', [$scope, $key])->fetch();
            if ($raced && hash_equals($raced['request_hash'], $requestHash)) {
                return [
                    'status' => (int)$raced['status_code'],
                    'data' => json_decode($raced['response_json'], true, 512, JSON_THROW_ON_ERROR),
                ];
            }
            throw new ApiError('Idempotency-Key đã được dùng cho dữ liệu khác', 409);
        }
        throw $e;
    }
    return ['status' => $status, 'data' => $data];
}

function parse_provider_date(array $provider): string {
    foreach (['effective_on', 'date'] as $field) {
        $candidate = $provider[$field] ?? null;
        if (is_string($candidate) && preg_match('/^\d{4}-\d{2}-\d{2}$/D', $candidate)) {
            return date_value($candidate);
        }
    }
    if (is_string($provider['time_last_update_utc'] ?? null)) {
        $parsed = DateTimeImmutable::createFromFormat('D, d M Y H:i:s O', $provider['time_last_update_utc']);
        if ($parsed !== false) {
            return $parsed->setTimezone(new DateTimeZone('UTC'))->format('Y-m-d');
        }
        $ts = strtotime($provider['time_last_update_utc']);
        if ($ts !== false) {
            return gmdate('Y-m-d', $ts);
        }
    }
    return gmdate('Y-m-d');
}

function sync_rates_from_provider(PDO $db, array $p): array {
    $providerUrl = (string)setting('FX_PROVIDER_URL', 'https://open.er-api.com/v6/latest/USD');
    $apiKey = trim((string)setting('FX_PROVIDER_API_KEY', ''));
    $headers = [
        'Accept: application/json',
        'X-Request-ID: ' . request_id(),
    ];
    if ($apiKey !== '') $headers[] = 'X-API-Key: ' . $apiKey;

    $curl = curl_init($providerUrl);
    curl_setopt_array($curl, [
        CURLOPT_CUSTOMREQUEST => 'GET',
        CURLOPT_RETURNTRANSFER => true,
        CURLOPT_TIMEOUT => 5,
        CURLOPT_CONNECTTIMEOUT => 5,
        CURLOPT_HTTPHEADER => $headers,
        CURLOPT_PROXY => '',
    ]);
    $raw = curl_exec($curl);
    $status = (int)curl_getinfo($curl, CURLINFO_HTTP_CODE);

    check($raw !== false && $status > 0, 'Không kết nối được nhà cung cấp tỷ giá bên ngoài', 503);
    if ($status === 401 || $status === 403) {
        throw new ApiError('Xác thực API key với nhà cung cấp tỷ giá thất bại', 502);
    }
    if ($status === 429) {
        throw new ApiError('Nhà cung cấp tỷ giá đang giới hạn tần suất (rate limit)', 503);
    }
    if ($status >= 500) {
        throw new ApiError('Nhà cung cấp tỷ giá gặp sự cố phía máy chủ', 502);
    }
    check($status === 200, 'Nhà cung cấp tỷ giá từ chối yêu cầu', 502);

    $provider = json_decode((string)$raw, true);
    check(
        is_array($provider) && ($provider['result'] ?? null) === 'success' && is_array($provider['rates'] ?? null),
        'Dữ liệu từ nhà cung cấp tỷ giá không hợp lệ',
        502,
    );

    $currencies = ['USD', 'EUR', 'JPY', 'VND'];
    $usd = [];
    foreach ($currencies as $code) {
        $rawRate = $provider['rates'][$code] ?? null;
        check(is_int($rawRate) || is_float($rawRate) || is_string($rawRate), "Thiếu tỷ giá $code từ nhà cung cấp", 502);
        $formatted = is_float($rawRate) ? rtrim(rtrim(sprintf('%.12F', $rawRate), '0'), '.') : trim((string)$rawRate);
        check(
            preg_match('/^(?:0|[1-9]\d*)(?:\.\d+)?$/D', $formatted) && bccomp($formatted, '0', 12) > 0,
            "Tỷ giá $code từ nhà cung cấp không hợp lệ",
            502,
        );
        $usd[$code] = $formatted;
    }

    $effectiveOn = parse_provider_date($provider);
    $source = isset($p['source']) ? text_value($p['source']) : 'open.er-api.com';

    $saved = [];
    $db->beginTransaction();
    try {
        foreach ($currencies as $base) {
            foreach ($currencies as $quote) {
                if ($base === $quote) continue;
                $crossRate = bcadd(bcdiv($usd[$quote], $usd[$base], 14), '0.0000000000005', 12);
                check(bccomp($crossRate, '0', 12) > 0, "Tỷ giá chéo $base/$quote không hợp lệ", 502);
                sql(
                    $db,
                    'INSERT INTO rates(base,quote,rate,effective_on,source) VALUES(?,?,?,?,?) ON DUPLICATE KEY UPDATE rate=VALUES(rate),source=VALUES(source)',
                    [$base, $quote, $crossRate, $effectiveOn, $source],
                );
                $saved[] = [
                    'base' => $base,
                    'quote' => $quote,
                    'rate' => $crossRate,
                    'effective_on' => $effectiveOn,
                    'source' => $source,
                ];
            }
        }
        $db->commit();
    } catch (Throwable $e) {
        if ($db->inTransaction()) $db->rollBack();
        throw $e;
    }

    return [
        'synced_count' => count($saved),
        'effective_on' => $effectiveOn,
        'source' => $source,
        'rates' => $saved,
    ];
}

function b64url_encode(string $data): string {
    return rtrim(strtr(base64_encode($data), '+/', '-_'), '=');
}

function run_self_tests(): void {
    check(converted('10.50', '25000', 'VND') === '262500', 'Quy đổi sai');
    check(converted('1', '1.005', 'USD') === '1.01', 'Làm tròn sai');
    check(display_money(-1050, 'USD') === '-10.50', 'Hiển thị sai');
    check(converted('1000000000000', '1000000000000', 'VND') === '1000000000000000000000000', 'Mất độ chính xác');

    $keyOpts = ['private_key_bits' => 2048, 'private_key_type' => OPENSSL_KEYTYPE_RSA];
    $tmpCnf = null;
    $res = @openssl_pkey_new($keyOpts);
    if ($res === false) {
        $tmpCnf = sys_get_temp_dir() . '/kthdv_openssl_' . getmypid() . '.cnf';
        file_put_contents($tmpCnf, "distinguished_name = req_distinguished_name\n[req_distinguished_name]\n");
        $keyOpts['config'] = $tmpCnf;
        $res = openssl_pkey_new($keyOpts);
    }
    check($res !== false, 'Không tạo được cặp khóa RSA cho self-test');
    $privPem = '';
    openssl_pkey_export($res, $privPem, null, $tmpCnf ? ['config' => $tmpCnf] : []);
    $pubPem = openssl_pkey_get_details($res)['key'];

    $otherRes = openssl_pkey_new($keyOpts);
    $otherPubPem = openssl_pkey_get_details($otherRes)['key'];
    if ($tmpCnf && is_file($tmpCnf)) @unlink($tmpCnf);

    $signJwt = static function (array $header, array $claims) use ($privPem): string {
        $unsigned = b64url_encode(json_encode($header, JSON_THROW_ON_ERROR)) . '.' . b64url_encode(json_encode($claims, JSON_THROW_ON_ERROR));
        $signature = '';
        openssl_sign($unsigned, $signature, $privPem, OPENSSL_ALGO_SHA256);
        return $unsigned . '.' . b64url_encode($signature);
    };

    $validToken = $signJwt(
        ['alg' => 'RS256', 'typ' => 'JWT'],
        ['sub' => '42', 'email' => 'admin@example.com', 'name' => 'Admin', 'role' => 'admin', 'exp' => time() + 300],
    );
    $verified = verify_jwt($validToken, $pubPem);
    check($verified['id'] === 42 && $verified['role'] === 'admin' && $verified['email'] === 'admin@example.com', 'Xác thực RS256 JWT hợp lệ thất bại');

    $expiredToken = $signJwt(
        ['alg' => 'RS256', 'typ' => 'JWT'],
        ['sub' => '42', 'email' => 'admin@example.com', 'role' => 'admin', 'exp' => time() - 10],
    );
    $expiredRejected = false;
    try {
        verify_jwt($expiredToken, $pubPem);
    } catch (ApiError $e) {
        $expiredRejected = ($e->getCode() === 401);
    }
    check($expiredRejected, 'Token hết hạn phải bị từ chối 401');

    $segments = explode('.', $validToken);
    $tamperedPayload = b64url_encode(json_encode(['sub' => '1', 'email' => 'hacker@example.com', 'role' => 'admin', 'exp' => time() + 300], JSON_THROW_ON_ERROR));
    $tamperedToken = $segments[0] . '.' . $tamperedPayload . '.' . $segments[2];
    $tamperedRejected = false;
    try {
        verify_jwt($tamperedToken, $pubPem);
    } catch (ApiError $e) {
        $tamperedRejected = ($e->getCode() === 401);
    }
    check($tamperedRejected, 'Token giả mạo chữ ký phải bị từ chối 401');

    $wrongKeyRejected = false;
    try {
        verify_jwt($validToken, $otherPubPem);
    } catch (ApiError $e) {
        $wrongKeyRejected = ($e->getCode() === 401);
    }
    check($wrongKeyRejected, 'Token sai khóa công khai phải bị từ chối 401');

    echo "PASS: BCMath, làm tròn, tiền lớn và RS256 JWT\n";
}

if (PHP_SAPI === 'cli' && in_array('--self-test', $_SERVER['argv'] ?? [], true)) {
    run_self_tests();
    return;
}

serve('fx', function (PDO $db, string $route, string $method, array $p, array $u): ?array {
    if ($route === '/rates' && $method === 'GET') {
        return sql($db, 'SELECT * FROM rates ORDER BY effective_on DESC,id DESC LIMIT 200')->fetchAll();
    }
    if ($route === '/rates' && $method === 'POST') {
        check(in_array($u['role'], ['admin', 'accountant'], true), 'Cần quyền admin hoặc kế toán', 403);
        return with_idempotency($db, 'rates_upsert', $p, function () use ($db, $p): array {
            fields($p, ['base', 'quote', 'rate', 'effective_on', 'source'], ['base', 'quote', 'rate', 'effective_on']);
            $base = currency_value($p['base']);
            $quote = currency_value($p['quote']);
            check($base !== $quote, 'Hai tiền tệ phải khác nhau');
            $rate = decimal_value($p['rate'], 12);
            $effective = date_value($p['effective_on']);
            $source = text_value($p['source'] ?? 'Nhập tay');
            sql(
                $db,
                'INSERT INTO rates(base,quote,rate,effective_on,source) VALUES(?,?,?,?,?) ON DUPLICATE KEY UPDATE rate=VALUES(rate),source=VALUES(source)',
                [$base, $quote, $rate, $effective, $source],
            );
            return [
                'status' => 201,
                'data' => [
                    'base' => $base,
                    'quote' => $quote,
                    'rate' => $rate,
                    'effective_on' => $effective,
                    'source' => $source,
                ],
            ];
        });
    }
    if ($route === '/rates/sync' && $method === 'POST') {
        check(in_array($u['role'], ['admin', 'accountant'], true), 'Cần quyền admin hoặc kế toán', 403);
        fields($p, ['source'], []);
        return with_idempotency($db, 'rates_sync', $p, fn(): array => sync_rates_from_provider($db, $p));
    }
    if ($route === '/webhooks/fx-rates' && $method === 'POST') {
        $expectedSecret = (string)setting('FX_WEBHOOK_SECRET', setting('INTERNAL_KEY', ''));
        $providedSecret = header_value('X-Webhook-Secret');
        if ($providedSecret === '') $providedSecret = header_value('X-API-Key');
        check(
            $expectedSecret !== '' && $providedSecret !== '' && hash_equals($expectedSecret, $providedSecret),
            'Chữ ký hoặc khóa webhook không hợp lệ',
            401,
        );
        fields($p, ['event_id', 'base', 'quote', 'rate', 'effective_on', 'source'], ['event_id', 'base', 'quote', 'rate', 'effective_on']);
        $eventId = text_value($p['event_id'], 128);
        $base = currency_value($p['base']);
        $quote = currency_value($p['quote']);
        check($base !== $quote, 'Hai tiền tệ phải khác nhau');
        $rate = decimal_value($p['rate'], 12);
        $effective = date_value($p['effective_on']);
        $source = text_value($p['source'] ?? 'Webhook');

        $seen = sql($db, "SELECT id FROM fx_idempotency WHERE scope='webhook' AND request_key=?", [$eventId])->fetch();
        if ($seen) {
            return ['received' => true, 'duplicate' => true, 'event_id' => $eventId];
        }

        $responsePayload = ['received' => true, 'duplicate' => false, 'event_id' => $eventId];
        $db->beginTransaction();
        try {
            sql(
                $db,
                'INSERT INTO fx_idempotency(scope,request_key,request_hash,status_code,response_json) VALUES(?,?,?,?,?)',
                ['webhook', $eventId, payload_hash($p), 200, json_encode($responsePayload, JSON_UNESCAPED_UNICODE | JSON_THROW_ON_ERROR)],
            );
            sql(
                $db,
                'INSERT INTO rates(base,quote,rate,effective_on,source) VALUES(?,?,?,?,?) ON DUPLICATE KEY UPDATE rate=VALUES(rate),source=VALUES(source)',
                [$base, $quote, $rate, $effective, $source],
            );
            $db->commit();
        } catch (PDOException $e) {
            if ($db->inTransaction()) $db->rollBack();
            if ($e->getCode() === '23000' || ($e->errorInfo[0] ?? '') === '23000') {
                return ['received' => true, 'duplicate' => true, 'event_id' => $eventId];
            }
            throw $e;
        } catch (Throwable $e) {
            if ($db->inTransaction()) $db->rollBack();
            throw $e;
        }
        return $responsePayload;
    }
    if ($route === '/convert' && $method === 'POST') {
        fields($p, ['base', 'quote', 'amount', 'as_of'], ['base', 'quote', 'amount', 'as_of']);
        $base = currency_value($p['base']);
        $quote = currency_value($p['quote']);
        $amount = decimal_value($p['amount'], SCALES[$base]);
        $asOf = date_value($p['as_of']);
        if ($base === $quote) {
            $rate = '1';
            $effective = $asOf;
            $source = 'Cùng tiền tệ';
        } else {
            $row = sql($db, 'SELECT * FROM rates WHERE base=? AND quote=? AND effective_on<=? ORDER BY effective_on DESC LIMIT 1', [$base, $quote, $asOf])->fetch();
            check($row, 'Chưa có tỷ giá phù hợp; admin cần nhập trước', 404);
            $rate = $row['rate'];
            $effective = $row['effective_on'];
            $source = $row['source'];
        }
        return [
            'amount' => $amount,
            'base' => $base,
            'quote' => $quote,
            'converted_amount' => converted($amount, $rate, $quote),
            'rate' => $rate,
            'effective_on' => $effective,
            'source' => $source,
        ];
    }
    return null;
});
