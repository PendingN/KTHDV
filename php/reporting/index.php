<?php
declare(strict_types=1);
require dirname(__DIR__) . '/common.php';

// Phạm vi xem báo cáo: bộ phận tài chính xem toàn công ty (hoặc lọc một phòng),
// trưởng phòng chỉ xem phòng mình, nhân viên không xem báo cáo tài chính.
function report_scope(array $u): ?int {
    if (in_array($u['role'], FINANCE_ROLES, true)) {
        $dept = $_GET['department_id'] ?? null;
        if ($dept === null || $dept === '') return null;
        check(is_string($dept) && preg_match('/^[1-9]\d*$/D', $dept), 'Phòng ban không hợp lệ');
        return (int)$dept;
    }
    check($u['role'] === 'manager' && is_int($u['department_id'] ?? null), 'Chỉ bộ phận tài chính hoặc trưởng phòng xem báo cáo', 403);
    return $u['department_id'];
}

function name_map(array $items): array {
    $names = [];
    foreach ($items as $item) $names[(string)$item['id']] = $item['name'];
    return $names;
}

function report_data(array $u, ?int $department, string $start, string $end): array {
    check($start <= $end, 'Khoảng thời gian không hợp lệ');
    $records = ledger_records($department, $start, $end);
    $categories = name_map(peer('ledger', 'GET', '/categories', $u['token']));
    $departments = name_map(peer('identity', 'GET', '/departments'));
    $reversed = [];
    foreach ($records as $item) if ($item['reversal_of'] !== null) $reversed[$item['reversal_of']] = true;
    $totals = ['income_minor' => 0, 'expense_minor' => 0];
    $byCategory = []; $byDepartment = []; $count = 0;
    foreach ($records as $item) {
        if ($item['currency'] !== 'VND' || !in_array($item['kind'], ['income', 'expense'], true)) continue;
        $key = $item['kind'] . '_minor';
        // Phiếu đảo có số tiền âm, triệt tiêu phiếu gốc.
        $totals[$key] = sum_money($totals[$key], $item['amount_minor']);
        $cat = (string)$item['category_id'];
        $byCategory[$cat] ??= ['category_id' => $item['category_id'], 'name' => $categories[$cat] ?? 'Khác', 'kind' => $item['kind'], 'amount_minor' => 0];
        $byCategory[$cat]['amount_minor'] = sum_money($byCategory[$cat]['amount_minor'], $item['amount_minor']);
        if ($item['kind'] === 'expense') {
            $dep = (string)($item['department_id'] ?? 0);
            $byDepartment[$dep] ??= ['department_id' => $item['department_id'], 'name' => $departments[$dep] ?? 'Chung', 'expense_minor' => 0];
            $byDepartment[$dep]['expense_minor'] = sum_money($byDepartment[$dep]['expense_minor'], $item['amount_minor']);
        }
        // Chỉ đếm phiếu còn hiệu lực: không đếm dòng đảo và phiếu gốc đã bị đảo.
        if ($item['reversal_of'] === null && !isset($reversed[$item['id']])) $count++;
    }
    $totals['net_minor'] = sum_money($totals['income_minor'], -$totals['expense_minor']);
    foreach (['income', 'expense', 'net'] as $key) $totals[$key] = display_money($totals[$key . '_minor'], 'VND');
    $byCategory = array_values(array_filter($byCategory, fn($row) => $row['amount_minor'] !== 0));
    $byDepartment = array_values(array_filter($byDepartment, fn($row) => $row['expense_minor'] !== 0));
    usort($byCategory, fn($a, $b) => $b['amount_minor'] <=> $a['amount_minor']);
    usort($byDepartment, fn($a, $b) => $b['expense_minor'] <=> $a['expense_minor']);
    return [
        'start' => $start, 'end' => $end, 'department_id' => $department, 'currency' => 'VND',
        'totals' => $totals, 'by_category' => $byCategory, 'by_department' => $byDepartment, 'record_count' => $count,
    ];
}

// Các ngày đến hạn của một khoản định kỳ trong khoảng [từ next, đến end]; giữ đúng ngày neo cuối tháng như Recurring.
function due_dates(string $next, string $period, int $anchor, string $end): array {
    $dates = [];
    $current = $next;
    for ($i = 0; $current <= $end && $i < 400; $i++) {
        $dates[] = $current;
        $d = new DateTimeImmutable($current . ' 00:00:00', new DateTimeZone('UTC'));
        if ($period === 'weekly') { $current = $d->modify('+7 days')->format('Y-m-d'); continue; }
        $y = (int)$d->format('Y') + ($period === 'yearly' ? 1 : 0);
        $m = (int)$d->format('n') + ($period === 'monthly' ? 1 : 0);
        if ($m > 12) { $m = 1; $y++; }
        $last = (int)(new DateTimeImmutable(sprintf('%04d-%02d-01', $y, $m)))->format('t');
        $current = sprintf('%04d-%02d-%02d', $y, $m, min($anchor, $last));
    }
    return $dates;
}

// Dự báo dòng tiền: số dư các quỹ VND hôm nay, trừ các khoản sẽ chi (đơn đang chờ duyệt/chờ chi, chi phí định kỳ),
// cộng thu bình quân 90 ngày qua nếu chọn. Chia theo tuần và cảnh báo ngày đầu tiên số dư âm.
function forecast(array $u, int $days, bool $withIncome): array {
    check(in_array($u['role'], FINANCE_ROLES, true), 'Chỉ bộ phận tài chính xem dự báo dòng tiền', 403);
    $today = (new DateTimeImmutable('now', new DateTimeZone('Asia/Ho_Chi_Minh')))->format('Y-m-d');
    $end = (new DateTimeImmutable($today))->modify("+$days days")->format('Y-m-d');
    $balance = 0;
    foreach (peer('ledger', 'GET', '/funds', $u['token']) as $f) if ($f['currency'] === 'VND' && $f['active']) $balance = sum_money($balance, $f['balance_minor']);
    $flows = []; $failed = [];
    try {
        foreach (peer('planning', 'GET', '/requests/forecast', $u['token']) as $r) {
            $on = max($r['expected_on'], $today);
            if ($on <= $end) $flows[] = ['on' => $on, 'kind' => 'request', 'label' => 'DN-' . $r['id'], 'status' => $r['status'], 'amount_minor' => -(int)$r['amount_minor']];
        }
    } catch (ApiError $error) { $failed[] = 'planning'; }
    $skipped = 0;
    try {
        foreach (peer('recurring', 'GET', '/subscriptions', $u['token']) as $s) {
            if (!$s['active']) continue;
            if ($s['currency'] !== 'VND') { $skipped++; continue; }
            foreach (due_dates(max($s['next_due'], $today), $s['period'], (int)$s['anchor_day'], $end) as $on)
                $flows[] = ['on' => $on, 'kind' => 'subscription', 'label' => $s['name'], 'status' => $s['period'], 'amount_minor' => -(int)$s['amount_minor']];
        }
    } catch (ApiError $error) { $failed[] = 'recurring'; }
    $daily = 0;
    if ($withIncome) {
        $from = (new DateTimeImmutable($today))->modify('-90 days')->format('Y-m-d');
        $income = 0;
        foreach (ledger_records(null, $from, $today) as $item)
            if ($item['currency'] === 'VND' && $item['kind'] === 'income') $income = sum_money($income, $item['amount_minor']);
        $daily = intdiv(max(0, $income), 90);
    }
    usort($flows, fn($a, $b) => [$a['on'], $a['amount_minor']] <=> [$b['on'], $b['amount_minor']]);
    $byDay = [];
    foreach ($flows as $f) $byDay[$f['on']] = sum_money($byDay[$f['on']] ?? 0, $f['amount_minor']);
    $buckets = []; $running = $balance; $lowest = ['on' => $today, 'balance_minor' => $balance]; $negative = null;
    $day = new DateTimeImmutable($today);
    for ($i = 0; $i <= $days; $i++) {
        $on = $day->modify("+$i days")->format('Y-m-d');
        $week = intdiv($i, 7);
        $buckets[$week] ??= ['start' => $on, 'end' => $on, 'income_minor' => 0, 'expense_minor' => 0, 'closing_minor' => 0];
        $in = $i > 0 ? $daily : 0;
        $out = -min(0, $byDay[$on] ?? 0);
        $running = sum_money($running, $in - $out);
        $buckets[$week]['end'] = $on;
        $buckets[$week]['income_minor'] = sum_money($buckets[$week]['income_minor'], $in);
        $buckets[$week]['expense_minor'] = sum_money($buckets[$week]['expense_minor'], $out);
        $buckets[$week]['closing_minor'] = $running;
        if ($running < $lowest['balance_minor']) $lowest = ['on' => $on, 'balance_minor' => $running];
        if ($running < 0 && $negative === null) $negative = $on;
    }
    $outTotal = 0;
    foreach ($flows as $f) $outTotal = sum_money($outTotal, -$f['amount_minor']);
    return [
        'start' => $today, 'end' => $end, 'days' => $days, 'currency' => 'VND',
        'opening_minor' => $balance, 'avg_daily_income_minor' => $daily, 'outflow_minor' => $outTotal,
        'closing_minor' => $running, 'lowest' => $lowest, 'negative_on' => $negative,
        'warning' => $negative === null ? null : 'Dự kiến quỹ âm từ ' . date('d/m/Y', strtotime($negative)) . ' nếu chi hết các khoản đã lên lịch',
        'buckets' => array_values($buckets), 'items' => array_slice($flows, 0, 100),
        'skipped_foreign' => $skipped, 'sources_failed' => $failed,
    ];
}

serve('reporting', function(PDO $db, string $route, string $method, array $p, array $u): ?array {
    if ($method === 'GET' && $route === '/forecast') {
        $days = (int)($_GET['days'] ?? 30);
        check(in_array($days, [30, 60, 90], true), 'Chọn dự báo 30, 60 hoặc 90 ngày');
        return forecast($u, $days, ($_GET['income'] ?? '1') !== '0');
    }
    // Ghi nhận lượt xem báo cáo là một thao tác riêng, không làm GET thay đổi dữ liệu.
    if ($method === 'POST' && $route === '/reports/requests') {
        $start = date_value($p['start'] ?? null); $end = date_value($p['end'] ?? null);
        check($start <= $end, 'Khoảng thời gian không hợp lệ');
        sql($db, 'INSERT INTO report_requests(user_id,start_on,end_on,created_on) VALUES(?,?,?,?)', [$u['id'], $start, $end, date('Y-m-d')]);
        return ['status' => 201, 'data' => ['start' => $start, 'end' => $end]];
    }
    if ($method !== 'GET' || !in_array($route, ['/reports', '/dashboard', '/compare'], true)) return null;
    $department = report_scope($u);
    $start = date_value($_GET['start'] ?? null); $end = date_value($_GET['end'] ?? null);
    $result = report_data($u, $department, $start, $end);
    if ($route === '/reports') return $result;
    if ($route === '/dashboard') {
        $funds = [];
        $total = 0;
        if (in_array($u['role'], FINANCE_ROLES, true)) {
            $funds = peer('ledger', 'GET', '/funds', $u['token']);
            foreach ($funds as $f) if ($f['currency'] === 'VND' && $f['active']) $total = sum_money($total, $f['balance_minor']);
        }
        // Gọi Planning để đếm đề nghị kinh phí theo trạng thái; Planning tạm ngừng thì báo cáo vẫn trả số liệu tiền.
        $requests = [];
        try {
            foreach (peer('planning', 'GET', '/requests?scope=all', $u['token']) as $item) {
                $requests[$item['status']] = ($requests[$item['status']] ?? 0) + 1;
            }
        } catch (ApiError $error) {
            $requests = [];
        }
        return $result + ['funds' => $funds, 'fund_total_minor' => $total, 'requests_by_status' => $requests ?: (object)[]];
    }
    // Còn lại là /compare: so sánh hai kỳ (biểu đồ chi phí theo phòng: tháng này so với tháng trước).
    $previous = report_data($u, $department, date_value($_GET['previous_start'] ?? null), date_value($_GET['previous_end'] ?? null));
    $difference = [];
    foreach (['income_minor', 'expense_minor', 'net_minor'] as $key) $difference[$key] = sum_money($result['totals'][$key], -$previous['totals'][$key]);
    return ['current' => $result, 'previous' => $previous, 'difference_minor' => $difference];
});
