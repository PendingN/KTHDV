<?php
declare(strict_types=1);

const SERVICE_NAMES = ['identity', 'ledger', 'planning', 'recurring', 'fx', 'reporting'];
const SCALES = ['VND' => 0, 'USD' => 2, 'EUR' => 2, 'JPY' => 0];
class ApiError extends RuntimeException {}

function check($ok, string $message, int $status = 422): void {
    if (!$ok) throw new ApiError($message, $status);
}

function setting(string $key, $default) {
    $value = getenv($key);
    return $value === false ? $default : $value;
}

function header_value(string $name): string {
    $upper = strtoupper(str_replace('-', '_', $name));
    foreach (['HTTP_' . $upper, 'REDIRECT_HTTP_' . $upper] as $serverKey) {
        if (isset($_SERVER[$serverKey]) && is_string($_SERVER[$serverKey])) {
            return trim($_SERVER[$serverKey]);
        }
    }
    if (function_exists('getallheaders')) {
        foreach (getallheaders() as $key => $val) {
            if (is_string($key) && strcasecmp($key, $name) === 0 && is_string($val)) {
                return trim($val);
            }
        }
    }
    return '';
}

function request_id(?string $incoming = null): string {
    if ($incoming !== null) {
        $clean = preg_replace('/[^A-Za-z0-9._:-]/', '', trim($incoming)) ?? '';
        $GLOBALS['__kthdv_request_id'] = ($clean !== '' && strlen($clean) <= 128) ? $clean : bin2hex(random_bytes(8));
    } elseif (empty($GLOBALS['__kthdv_request_id'])) {
        $fromHeader = header_value('X-Request-ID');
        $clean = preg_replace('/[^A-Za-z0-9._:-]/', '', $fromHeader) ?? '';
        $GLOBALS['__kthdv_request_id'] = ($clean !== '' && strlen($clean) <= 128) ? $clean : bin2hex(random_bytes(8));
    }
    return $GLOBALS['__kthdv_request_id'];
}

function b64url_decode(string $input): ?string {
    if ($input === '' || !preg_match('/^[A-Za-z0-9_-]+$/D', $input)) return null;
    $remainder = strlen($input) % 4;
    if ($remainder === 1) return null;
    if ($remainder > 0) $input .= str_repeat('=', 4 - $remainder);
    $decoded = base64_decode(strtr($input, '-_', '+/'), true);
    return $decoded === false ? null : $decoded;
}

function verify_jwt(string $token, ?string $publicKeyPem = null): array {
    $parts = explode('.', $token);
    check(count($parts) === 3, 'Phiên đã hết hạn hoặc token không hợp lệ', 401);
    [$h, $p, $s] = $parts;
    $headerRaw = b64url_decode($h);
    $payloadRaw = b64url_decode($p);
    $sig = b64url_decode($s);
    check($headerRaw !== null && $payloadRaw !== null && $sig !== null, 'Phiên đã hết hạn hoặc token không hợp lệ', 401);

    $header = json_decode($headerRaw, true);
    $claims = json_decode($payloadRaw, true);
    check(is_array($header) && is_array($claims), 'Phiên đã hết hạn hoặc token không hợp lệ', 401);
    check(($header['alg'] ?? null) === 'RS256', 'Phiên đã hết hạn hoặc token không hợp lệ', 401);

    $pem = $publicKeyPem ?? (getenv('JWT_PUBLIC_KEY') ?: @file_get_contents((string)setting('JWT_PUBLIC_KEY_FILE', dirname(__DIR__) . '/data/jwt_public.pem')));
    check(is_string($pem) && trim($pem) !== '', 'Phiên đã hết hạn hoặc token không hợp lệ', 401);
    $pem = str_replace('\\n', "\n", trim($pem));
    $pubKey = @openssl_pkey_get_public($pem);
    check($pubKey !== false, 'Phiên đã hết hạn hoặc token không hợp lệ', 401);

    $verified = @openssl_verify("$h.$p", $sig, $pubKey, OPENSSL_ALGO_SHA256);
    check($verified === 1, 'Phiên đã hết hạn hoặc token không hợp lệ', 401);

    $exp = $claims['exp'] ?? null;
    check((is_int($exp) || is_float($exp)) && $exp > time(), 'Phiên đã hết hạn hoặc token không hợp lệ', 401);

    $sub = $claims['sub'] ?? null;
    $validSub = (is_int($sub) && $sub > 0) || (is_string($sub) && preg_match('/^[1-9]\d*$/D', $sub));
    check($validSub, 'Phiên đã hết hạn hoặc token không hợp lệ', 401);

    $email = $claims['email'] ?? null;
    $role = $claims['role'] ?? null;
    check(is_string($email) && trim($email) !== '', 'Phiên đã hết hạn hoặc token không hợp lệ', 401);
    check(is_string($role) && trim($role) !== '', 'Phiên đã hết hạn hoặc token không hợp lệ', 401);

    $dept = $claims['dept'] ?? null;
    check($dept === null || is_int($dept), 'Phiên đã hết hạn hoặc token không hợp lệ', 401);

    return [
        'id' => (int)$sub,
        'email' => $email,
        'name' => is_string($claims['name'] ?? null) ? $claims['name'] : '',
        'role' => $role,
        'active' => 1,
        'department_id' => $dept,
        'jti' => is_string($claims['jti'] ?? null) ? $claims['jti'] : '',
        'token' => $token,
    ];
}

function fields(array $body, array $allowed, array $required): void {
    check(!array_diff(array_keys($body), $allowed) && !array_diff($required, array_keys($body)), 'Thiếu trường hoặc có trường không được phép');
}

function text_value($value, int $max = 120): string {
    check(is_string($value) && mb_strlen(trim($value)) > 0 && mb_strlen(trim($value)) <= $max, 'Nội dung không hợp lệ');
    return trim($value);
}

function date_value($value): string {
    check(is_string($value) && preg_match('/^\d{4}-\d{2}-\d{2}$/D', $value), 'Ngày không hợp lệ');
    [$year, $month, $day] = array_map('intval', explode('-', $value));
    check(checkdate($month, $day, $year), 'Ngày không hợp lệ');
    return $value;
}

function currency_value($value): string {
    check(is_string($value) && array_key_exists($value, SCALES), 'Tiền tệ không hợp lệ');
    return $value;
}

function decimal_value($value, int $scale): string {
    check(is_string($value) || is_int($value) || is_float($value), 'Số tiền không hợp lệ');
    $amount = is_float($value) ? rtrim(rtrim(sprintf('%.' . max($scale, 12) . 'F', $value), '0'), '.') : trim((string)$value);
    check(preg_match('/^(?:0|[1-9]\d*)(?:\.\d+)?$/D', $amount), 'Số tiền không hợp lệ');
    $fraction = explode('.', $amount)[1] ?? '';
    check(!preg_match('/[1-9]/', substr($fraction, $scale)), 'Quá nhiều chữ số thập phân');
    check(bccomp($amount, '0', $scale) > 0 && bccomp($amount, '1000000000000', $scale) <= 0, 'Số tiền phải dương và không quá 10^12');
    return $amount;
}

function display_money($minor, string $unit): string {
    return bcdiv((string)$minor, bcpow('10', (string)SCALES[$unit], 0), SCALES[$unit]);
}

function sum_money($a, $b): int {
    $sum = bcadd((string)$a, (string)$b, 0);
    check(bccomp($sum, (string)PHP_INT_MAX, 0) <= 0 && bccomp($sum, (string)PHP_INT_MIN, 0) >= 0, 'Tổng tiền vượt giới hạn');
    return (int)$sum;
}

function sql(PDO $db, string $query, array $args = []): PDOStatement {
    $statement = $db->prepare($query);
    $statement->execute($args);
    return $statement;
}

function peer(string $name, string $method, string $path, ?string $token = null, ?array $body = null): array {
    $base = rtrim((string)setting(strtoupper($name) . '_URL', 'http://127.0.0.1:' . ((int)setting('PORT_BASE', 8001) + array_search($name, SERVICE_NAMES, true))), '/');
    $curl = curl_init($base . $path);
    $headers = [
        $token ? 'Authorization: Bearer ' . $token : 'X-Service-Key: ' . setting('INTERNAL_KEY', ''),
        'X-Request-ID: ' . request_id(),
    ];
    if ($body !== null) $headers[] = 'Content-Type: application/json';
    curl_setopt_array($curl, [
        CURLOPT_CUSTOMREQUEST => $method,
        CURLOPT_RETURNTRANSFER => true,
        CURLOPT_TIMEOUT => 10,
        CURLOPT_CONNECTTIMEOUT => 5,
        CURLOPT_HTTPHEADER => $headers,
        CURLOPT_PROXY => '',
    ]);
    if ($body !== null) curl_setopt($curl, CURLOPT_POSTFIELDS, json_encode($body, JSON_THROW_ON_ERROR));
    $raw = curl_exec($curl);
    $status = (int)curl_getinfo($curl, CURLINFO_HTTP_CODE);
    check($raw !== false && $status > 0, "Service $name không kết nối được", 503);
    if ($status >= 500) {
        $decoded = json_decode($raw, true);
        $detail = is_array($decoded) && is_string($decoded['detail'] ?? null) && $decoded['detail'] !== ''
            ? $decoded['detail']
            : "Service $name gặp lỗi phía sau";
        throw new ApiError($detail, 502);
    }
    $result = json_decode($raw, true);
    check(is_array($result), "Service $name trả dữ liệu không hợp lệ", 503);
    check($status < 400, is_string($result['detail'] ?? null) ? $result['detail'] : "Service $name báo lỗi", $status);
    return $result;
}

const FINANCE_ROLES = ['accountant', 'chief', 'director', 'admin']; // chief: kế toán trưởng

// JWT chỉ chứng minh token do Identity ký; phiên còn hiệu lực và vai trò, phòng ban hiện tại phải hỏi Identity
// để đăng xuất, khóa tài khoản hoặc đổi vai trò có hiệu lực ngay.
function session_user(array $user): array {
    $invalid = 'Phiên đã hết hạn hoặc tài khoản bị khóa';
    check(is_string($user['jti'] ?? null) && $user['jti'] !== '' && strlen($user['jti']) <= 64, $invalid, 401);
    try {
        $fresh = peer('identity', 'POST', '/internal/sessions/check', null, ['jti' => $user['jti']]);
    } catch (ApiError $error) {
        check($error->getCode() !== 401, $invalid, 401);
        throw new ApiError('Chưa kiểm tra được phiên đăng nhập', 503);
    }
    check(($fresh['id'] ?? null) === $user['id'], $invalid, 401);
    return array_merge($user, [
        'email' => (string)$fresh['email'],
        'name' => (string)($fresh['name'] ?? ''),
        'role' => (string)$fresh['role'],
        'department_id' => is_int($fresh['department_id'] ?? null) ? $fresh['department_id'] : null,
    ]);
}

// Đọc phiếu thu/chi từ Ledger; $department = null nghĩa là toàn công ty.
function ledger_records(?int $department, string $start, string $end): array {
    $result = [];
    do {
        $params = ['start' => $start, 'end' => $end, 'offset' => count($result)];
        if ($department !== null) $params['department_id'] = $department;
        $query = http_build_query($params);
        $page = peer('ledger', 'GET', "/internal/transactions?$query");
        array_push($result, ...$page);
    } while (count($page) === 500);
    return $result;
}

function cors_headers(): void {
    if (headers_sent()) return;
    $origin = $_SERVER['HTTP_ORIGIN'] ?? '';
    $pattern = (string)setting('CORS_ORIGIN_REGEX', '^http://(127\.0\.0\.1|localhost)(:\d+)?$');
    if ($origin === '' || !preg_match('#' . str_replace('#', '\\#', $pattern) . '#D', $origin)) return;
    header('Access-Control-Allow-Origin: ' . $origin);
    header('Vary: Origin');
    header('Access-Control-Allow-Methods: GET, POST, PUT, PATCH, DELETE');
    header('Access-Control-Allow-Headers: Authorization, Content-Type, Idempotency-Key, X-Request-ID');
    header('Access-Control-Expose-Headers: X-Request-ID');
}

function send($value, int $status = 200): void {
    if (!headers_sent()) {
        cors_headers();
        http_response_code($status);
        header('X-Request-ID: ' . request_id());
        if ($status === 401) header('WWW-Authenticate: Bearer');
        header('Content-Type: application/json; charset=utf-8');
    }
    echo json_encode($value, JSON_UNESCAPED_UNICODE | JSON_THROW_ON_ERROR);
}

function build_openapi_spec(string $name, array $metadata): array {
    $paths = [
        '/health' => [
            'get' => [
                'summary' => 'Kiểm tra trạng thái dịch vụ và kết nối MySQL',
                'responses' => [
                    '200' => ['description' => 'Dịch vụ hoạt động bình thường'],
                    '503' => ['description' => 'Không kết nối được cơ sở dữ liệu'],
                ],
            ],
        ],
        '/auth/login' => [
            'post' => [
                'summary' => 'Đăng nhập qua Identity Service để nhận RS256 JWT',
                'requestBody' => [
                    'required' => true,
                    'content' => [
                        'application/json' => [
                            'schema' => [
                                'type' => 'object',
                                'required' => ['email', 'password'],
                                'properties' => [
                                    'email' => ['type' => 'string', 'format' => 'email'],
                                    'password' => ['type' => 'string'],
                                ],
                            ],
                        ],
                    ],
                ],
                'responses' => [
                    '200' => ['description' => 'Đăng nhập thành công'],
                    '401' => ['description' => 'Sai thông tin đăng nhập'],
                ],
            ],
        ],
        '/auth/me' => [
            'get' => [
                'summary' => 'Xác thực và đọc claims người dùng từ RS256 JWT',
                'security' => [['BearerAuth' => []]],
                'responses' => [
                    '200' => ['description' => 'Thông tin người dùng hiện tại'],
                    '401' => ['description' => 'Token thiếu hoặc không hợp lệ'],
                ],
            ],
        ],
        '/auth/logout' => [
            'post' => [
                'summary' => 'Thu hồi phiên đăng nhập hiện tại trên Identity Service',
                'security' => [['BearerAuth' => []]],
                'responses' => [
                    '200' => ['description' => 'Đã đăng xuất'],
                    '401' => ['description' => 'Token thiếu hoặc không hợp lệ'],
                ],
            ],
        ],
    ];

    foreach ($metadata['actions'] ?? [] as $action) {
        $method = strtolower((string)($action['method'] ?? 'get'));
        $rawPath = (string)($action['path'] ?? '/');
        [$routePath, $queryString] = array_pad(explode('?', $rawPath, 2), 2, '');
        $parameters = [];
        if (preg_match_all('/\{([a-zA-Z0-9_]+)\}/', $routePath, $matches)) {
            foreach ($matches[1] as $paramName) {
                $parameters[] = [
                    'name' => $paramName,
                    'in' => 'path',
                    'required' => true,
                    'schema' => ['type' => 'integer'],
                ];
            }
        }
        if ($queryString !== '') {
            parse_str($queryString, $queryParams);
            foreach ($queryParams as $qKey => $qVal) {
                $parameters[] = [
                    'name' => (string)$qKey,
                    'in' => 'query',
                    'required' => true,
                    'schema' => ['type' => 'string', 'example' => (string)$qVal],
                ];
            }
        }
        if ($name === 'fx' && $method === 'post' && $routePath === '/rates') {
            $parameters[] = [
                'name' => 'Idempotency-Key',
                'in' => 'header',
                'required' => false,
                'schema' => ['type' => 'string'],
                'description' => 'Khóa chống xử lý trùng lặp khi client gửi lại yêu cầu',
            ];
        }
        $operation = [
            'summary' => (string)($action['label'] ?? "$method $routePath"),
            'security' => [['BearerAuth' => []]],
            'responses' => [
                $method === 'post' && $routePath === '/rates' ? '201' : '200' => ['description' => 'Thành công'],
                '401' => ['description' => 'Chưa xác thực'],
            ],
        ];
        if ($parameters) $operation['parameters'] = $parameters;
        if (is_array($action['body'] ?? null)) {
            $props = [];
            foreach ($action['body'] as $field => $sample) {
                $type = is_int($sample) ? 'integer' : (is_bool($sample) ? 'boolean' : (is_float($sample) ? 'number' : 'string'));
                $props[$field] = ['type' => $type, 'example' => $sample];
            }
            $operation['requestBody'] = [
                'required' => true,
                'content' => [
                    'application/json' => [
                        'schema' => [
                            'type' => 'object',
                            'properties' => $props ?: (object)[],
                        ],
                        'example' => $action['body'],
                    ],
                ],
            ];
        }
        $paths[$routePath][$method] = $operation;
    }

    if ($name === 'fx') {
        $paths['/rates/sync']['post'] = [
            'summary' => 'Đồng bộ 12 cặp tỷ giá ngoại tệ từ nhà cung cấp bên thứ ba (Admin)',
            'security' => [['BearerAuth' => []]],
            'parameters' => [
                [
                    'name' => 'Idempotency-Key',
                    'in' => 'header',
                    'required' => false,
                    'schema' => ['type' => 'string'],
                ],
            ],
            'requestBody' => [
                'required' => false,
                'content' => [
                    'application/json' => [
                        'schema' => [
                            'type' => 'object',
                            'properties' => [
                                'source' => ['type' => 'string', 'example' => 'open.er-api.com'],
                            ],
                        ],
                    ],
                ],
            ],
            'responses' => [
                '200' => ['description' => 'Đồng bộ thành công 12 cặp tỷ giá'],
                '401' => ['description' => 'Chưa đăng nhập'],
                '403' => ['description' => 'Cần quyền admin'],
                '409' => ['description' => 'Xung đột Idempotency-Key với payload khác'],
                '502' => ['description' => 'Nhà cung cấp tỷ giá trả lỗi hoặc sai API key'],
                '503' => ['description' => 'Nhà cung cấp tỷ giá quá tải (429) hoặc mất kết nối'],
            ],
        ];
        $paths['/webhooks/fx-rates']['post'] = [
            'summary' => 'Webhook nhận thông báo cập nhật tỷ giá từ đối tác bên ngoài',
            'security' => [['WebhookSecret' => []]],
            'requestBody' => [
                'required' => true,
                'content' => [
                    'application/json' => [
                        'schema' => [
                            'type' => 'object',
                            'required' => ['event_id', 'base', 'quote', 'rate', 'effective_on'],
                            'properties' => [
                                'event_id' => ['type' => 'string', 'example' => 'evt_fx_20261019_01'],
                                'base' => ['type' => 'string', 'example' => 'USD'],
                                'quote' => ['type' => 'string', 'example' => 'VND'],
                                'rate' => ['type' => 'string', 'example' => '25450'],
                                'effective_on' => ['type' => 'string', 'format' => 'date', 'example' => '2026-10-19'],
                                'source' => ['type' => 'string', 'example' => 'Provider Webhook'],
                            ],
                        ],
                    ],
                ],
            ],
            'responses' => [
                '200' => ['description' => 'Đã ghi nhận sự kiện webhook (idempotent theo event_id)'],
                '401' => ['description' => 'Sai hoặc thiếu X-Webhook-Secret / X-API-Key'],
                '422' => ['description' => 'Dữ liệu sự kiện không hợp lệ'],
            ],
        ];
    }

    if ($name === 'reporting') {
        $paths['/reports/requests']['post'] = [
            'summary' => 'Ghi nhận lịch sử yêu cầu xem báo cáo thu chi',
            'security' => [['BearerAuth' => []]],
            'requestBody' => [
                'required' => true,
                'content' => [
                    'application/json' => [
                        'schema' => [
                            'type' => 'object',
                            'required' => ['start', 'end'],
                            'properties' => [
                                'start' => ['type' => 'string', 'format' => 'date', 'example' => '2026-10-01'],
                                'end' => ['type' => 'string', 'format' => 'date', 'example' => '2026-10-31'],
                            ],
                        ],
                    ],
                ],
            ],
            'responses' => [
                '201' => ['description' => 'Đã lưu lượt xem báo cáo'],
                '401' => ['description' => 'Chưa đăng nhập'],
                '422' => ['description' => 'Khoảng ngày không hợp lệ'],
            ],
        ];
    }

    return [
        'openapi' => '3.0.3',
        'info' => [
            'title' => ucfirst($name) . ' Service',
            'version' => '1.0.0',
            'description' => "Tài liệu OpenAPI 3.0.3 cho dịch vụ $name",
        ],
        'paths' => $paths,
        'components' => [
            'securitySchemes' => [
                'BearerAuth' => [
                    'type' => 'http',
                    'scheme' => 'bearer',
                    'bearerFormat' => 'JWT',
                ],
                'WebhookSecret' => [
                    'type' => 'apiKey',
                    'in' => 'header',
                    'name' => 'X-Webhook-Secret',
                ],
            ],
        ],
    ];
}

function swagger_html(string $name): string {
    $title = htmlspecialchars(ucfirst($name) . ' Service - Swagger UI', ENT_QUOTES, 'UTF-8');
    return <<<HTML
<!DOCTYPE html>
<html lang="vi">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{$title}</title>
  <link rel="stylesheet" href="https://unpkg.com/swagger-ui-dist@5/swagger-ui.css">
</head>
<body>
  <div id="swagger-ui"></div>
  <script src="https://unpkg.com/swagger-ui-dist@5/swagger-ui-bundle.js"></script>
  <script>
    window.onload = function () {
      SwaggerUIBundle({
        url: './openapi.json',
        dom_id: '#swagger-ui',
        deepLinking: true,
        persistAuthorization: true
      });
    };
  </script>
</body>
</html>
HTML;
}

function run_schema_setup(string $dsn, string $user, string $password, array $pdoOptions, string $database, string $schema): void {
    $setupDb = new PDO($dsn, $user, $password, $pdoOptions);
    $setupDb->exec("CREATE DATABASE IF NOT EXISTS `$database` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci");
    $setupDb->exec("USE `$database`");
    foreach (explode(';', $schema) as $statement) {
        if (trim($statement) !== '') {
            $setupDb->exec($statement . ' ENGINE=InnoDB');
        }
    }
}

function is_mysql_unavailable(PDOException $error): bool {
    $codes = [1040, 1049, 2002, 2003, 2006, 2013];
    if (in_array((int)$error->getCode(), $codes, true)) return true;
    if (in_array((int)($error->errorInfo[1] ?? 0), $codes, true)) return true;
    return (bool)preg_match('/\[(?:1040|1049|2002|2003|2006|2013)\]/', $error->getMessage());
}

function serve(string $name, callable $handler): void {
    $root = dirname(__DIR__);
    request_id(header_value('X-Request-ID'));
    try {
        $metadata = json_decode((string)file_get_contents(__DIR__ . "/$name/service.json"), true, 512, JSON_THROW_ON_ERROR);
        $config = is_file($root . '/config.local.json')
            ? json_decode(ltrim((string)file_get_contents($root . '/config.local.json'), "\xEF\xBB\xBF"), true, 512, JSON_THROW_ON_ERROR)
            : [];
        $database = setting('DB_PREFIX', $config['prefix'] ?? 'kthdv_cty_') . $name;
        check(preg_match('/^[a-zA-Z0-9_]{1,64}$/D', $database), 'Tên database không hợp lệ');
        $dsn = 'mysql:host=' . setting('DB_HOST', $config['host'] ?? '127.0.0.1') . ';port=' . setting('DB_PORT', $config['port'] ?? 3306) . ';charset=utf8mb4';
        $dbUser = (string)setting('DB_USER', $config['user'] ?? 'root');
        $dbPassword = (string)setting('DB_PASSWORD', $config['password'] ?? '');
        $pdoOptions = [
            PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
            PDO::ATTR_EMULATE_PREPARES => false,
            PDO::ATTR_DEFAULT_FETCH_MODE => PDO::FETCH_ASSOC,
        ];

        $setup = PHP_SAPI === 'cli' && in_array('--setup', $_SERVER['argv'] ?? [], true);
        if ($setup) {
            run_schema_setup($dsn, $dbUser, $dbPassword, $pdoOptions, $database, (string)$metadata['schema']);
            return;
        }

        $route = (string)parse_url($_SERVER['REQUEST_URI'] ?? '/', PHP_URL_PATH);
        $method = $_SERVER['REQUEST_METHOD'] ?? 'GET';
        if ($method === 'OPTIONS') {
            cors_headers();
            if (!headers_sent()) {
                header('X-Request-ID: ' . request_id());
                http_response_code(204);
            }
            return;
        }
        if ($method === 'GET' && in_array($route, ['/', '/admin'], true)) {
            if (!headers_sent()) {
                header('X-Request-ID: ' . request_id());
                header('Content-Type: text/html; charset=utf-8');
            }
            readfile($root . '/giao_dien/admin.html');
            return;
        }
        if ($method === 'GET' && $route === '/docs') {
            if (!headers_sent()) {
                cors_headers();
                header('X-Request-ID: ' . request_id());
                header('Content-Type: text/html; charset=utf-8');
            }
            echo swagger_html($name);
            return;
        }
        if ($method === 'GET' && $route === '/openapi.json') {
            send(build_openapi_spec($name, $metadata));
            return;
        }

        $autoSetup = in_array(strtolower((string)setting('AUTO_SETUP', '0')), ['1', 'true', 'yes'], true);
        $connectDb = static function () use ($dsn, $dbUser, $dbPassword, $pdoOptions, $database, $metadata, $autoSetup): PDO {
            $marker = sys_get_temp_dir() . '/kthdv_autosetup_' . md5($dsn . '|' . $database . '|' . ($metadata['schema'] ?? '')) . '.ok';
            if ($autoSetup && !is_file($marker)) {
                run_schema_setup($dsn, $dbUser, $dbPassword, $pdoOptions, $database, (string)$metadata['schema']);
                @file_put_contents($marker, '1');
            }
            try {
                return new PDO($dsn . ';dbname=' . $database, $dbUser, $dbPassword, $pdoOptions);
            } catch (PDOException $e) {
                $unknownDb = (int)$e->getCode() === 1049 || (int)($e->errorInfo[1] ?? 0) === 1049 || str_contains($e->getMessage(), '[1049]');
                if ($autoSetup && $unknownDb) {
                    run_schema_setup($dsn, $dbUser, $dbPassword, $pdoOptions, $database, (string)$metadata['schema']);
                    @file_put_contents($marker, '1');
                    return new PDO($dsn . ';dbname=' . $database, $dbUser, $dbPassword, $pdoOptions);
                }
                throw $e;
            }
        };

        if ($method === 'GET' && $route === '/health') {
            try {
                $db = $connectDb();
                sql($db, 'SELECT 1')->fetch();
                send(['service' => $name, 'status' => 'ok', 'database' => 'connected']);
            } catch (Throwable $healthError) {
                send(['service' => $name, 'status' => 'degraded', 'detail' => 'Chưa kết nối được cơ sở dữ liệu. Kiểm tra MySQL rồi thử lại.'], 503);
            }
            return;
        }

        $db = $connectDb();
        $raw = (string)file_get_contents('php://input', false, null, 0, 65537);
        check(strlen($raw) <= 65536, 'JSON quá lớn', 413);
        $body = $raw === '' ? [] : json_decode($raw, true);
        check(is_array($body) && ($raw === '' || substr(ltrim($raw), 0, 1) === '{') && json_last_error() === JSON_ERROR_NONE, 'Cần JSON object hợp lệ');

        if ($method === 'POST' && $route === '/auth/login') {
            send(peer('identity', $method, $route, null, $body));
            return;
        }

        if (str_starts_with($route, '/internal/')) {
            $expectedKey = (string)setting('INTERNAL_KEY', '');
            $providedKey = header_value('X-Service-Key');
            check($expectedKey !== '' && $providedKey !== '' && hash_equals($expectedKey, $providedKey), 'Chỉ dành cho giao tiếp nội bộ', 403);
            $user = ['id' => (int)header_value('X-User-ID'), 'role' => 'internal', 'token' => ''];
        } elseif (str_starts_with($route, '/webhooks/')) {
            $user = ['id' => 0, 'role' => 'webhook', 'token' => ''];
        } else {
            $authHeader = header_value('Authorization');
            check(preg_match('/^Bearer\s+(\S+)$/iD', $authHeader, $match), 'Cần đăng nhập', 401);
            $user = session_user(verify_jwt($match[1]));
            $user['token'] = $match[1];
        }

        if ($method === 'GET' && $route === '/auth/me') {
            $public = $user;
            unset($public['token'], $public['jti']);
            send($public);
            return;
        }
        if ($method === 'POST' && $route === '/auth/logout') {
            send(peer('identity', $method, $route, $user['token']));
            return;
        }
        if (str_starts_with($route, '/admin/')) {
            check($user['role'] === 'admin', 'Cần quyền admin', 403);
            if ($method === 'GET' && $route === '/admin/actions') {
                $services = [];
                foreach (SERVICE_NAMES as $i => $service) {
                    $services[] = ['name' => $service, 'url' => 'http://127.0.0.1:' . ((int)setting('PORT_BASE', 8001) + $i) . '/admin'];
                }
                send(['service' => $name, 'actions' => $metadata['actions'], 'services' => $services]);
                return;
            }
            if ($method === 'GET' && $route === '/admin/data') {
                $data = [];
                foreach ($metadata['tables'] as $label => $query) {
                    $data[$label] = sql($db, $query)->fetchAll();
                }
                send($data);
                return;
            }
        }
        $result = $handler($db, $route, $method, $body, $user);
        check($result !== null, 'Không tìm thấy API', 404);
        if (array_key_exists('data', $result) && is_int($result['status'] ?? null)) {
            send($result['data'], $result['status']);
        } else {
            send($result, 200);
        }
    } catch (ApiError $error) {
        send(['detail' => $error->getMessage()], $error->getCode());
    } catch (Throwable $error) {
        error_log((string)$error);
        if ($error instanceof PDOException && ($error->getCode() === '23000' || ($error->errorInfo[0] ?? '') === '23000')) {
            send(['detail' => 'Dữ liệu trùng hoặc vi phạm ràng buộc'], 409);
        } elseif ($error instanceof PDOException && is_mysql_unavailable($error)) {
            send(['detail' => 'Chưa kết nối được cơ sở dữ liệu. Kiểm tra MySQL rồi thử lại.'], 503);
        } else {
            send(['detail' => 'Lỗi xử lý dữ liệu'], 500);
        }
        if (PHP_SAPI === 'cli') exit(1);
    }
}
