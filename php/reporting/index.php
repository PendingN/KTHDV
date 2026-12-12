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

serve('reporting', function(PDO $db, string $route, string $method, array $p, array $u): ?array {
    // Ghi nhận lượt xem báo cáo là một thao tác riêng, không làm GET thay đổi dữ liệu.
    if ($method === 'POST' && $route === '/reports/requests') {
        $start = date_value($p['start'] ?? null); $end = date_value($p['end'] ?? null);
        check($start <= $end, 'Khoảng thời gian không hợp lệ');
        sql($db, 'INSERT INTO report_requests(user_id,start_on,end_on,created_on) VALUES(?,?,?,?)', [$u['id'], $start, $end, date('Y-m-d')]);
        return ['status' => 201, 'data' => ['start' => $start, 'end' => $end]];
    }
    if ($method !== 'GET' || !in_array($route, ['/reports', '/dashboard', '/compare', '/reports.csv'], true)) return null;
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
    if ($route === '/compare') {
        $previous = report_data($u, $department, date_value($_GET['previous_start'] ?? null), date_value($_GET['previous_end'] ?? null));
        $difference = [];
        foreach (['income_minor', 'expense_minor', 'net_minor'] as $key) $difference[$key] = sum_money($result['totals'][$key], -$previous['totals'][$key]);
        return ['current' => $result, 'previous' => $previous, 'difference_minor' => $difference];
    }
    $stream = fopen('php://temp', 'w+'); fwrite($stream, "\xEF\xBB\xBF");
    $csv = fn(array $row) => fputcsv($stream, $row, ',', '"', '\\');
    $csv(['Báo cáo thu chi', $start, $end]);
    $csv(['Tổng thu', $result['totals']['income']]);
    $csv(['Tổng chi', $result['totals']['expense']]);
    $csv(['Chênh lệch', $result['totals']['net']]);
    $csv([]);
    $csv(['Khoản mục', 'Loại', 'Số tiền (VND)']);
    foreach ($result['by_category'] as $row) $csv([$row['name'], $row['kind'] === 'income' ? 'Thu' : 'Chi', display_money($row['amount_minor'], 'VND')]);
    $csv([]);
    $csv(['Phòng ban', 'Chi phí (VND)']);
    foreach ($result['by_department'] as $row) $csv([$row['name'], display_money($row['expense_minor'], 'VND')]);
    rewind($stream); $content = stream_get_contents($stream); fclose($stream); return ['_csv' => $content];
});
