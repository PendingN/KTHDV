import { peer, query, safe } from '../common.js';

export async function usage(pool, user) {
  const budgets = await query(pool, 'SELECT * FROM budgets WHERE user_id=?', [user]);
  const totalsByPeriod = new Map();

  for (const budget of budgets) {
    const period = `${budget.start_on}:${budget.end_on}`;
    if (!totalsByPeriod.has(period)) {
      const items = await peer(
        'ledger',
        'GET',
        `/internal/expense-totals/${user}?start=${budget.start_on}&end=${budget.end_on}`,
      );
      const totals = new Map();
      for (const item of items) {
        const key = `${item.category_id}:${item.currency}`;
        totals.set(key, (totals.get(key) ?? 0n) + BigInt(item.total_minor));
      }
      totalsByPeriod.set(period, totals);
    }

    const key = `${budget.category_id}:${budget.currency}`;
    budget.spent_minor = safe(totalsByPeriod.get(period).get(key) ?? 0n);
    budget.used_percent =
      Math.round((budget.spent_minor * 10000) / Number(budget.limit_minor)) / 100;
  }
  return budgets;
}
