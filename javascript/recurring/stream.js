export function createStreamHub(pingMs = 25000) {
  const clients = new Map();

  function add(userId, res, req) {
    const key = Number(userId);
    let set = clients.get(key);
    if (!set) {
      set = new Set();
      clients.set(key, set);
    }
    set.add(res);

    let cleaned = false;
    function cleanup() {
      if (cleaned) return;
      cleaned = true;
      clearInterval(timer);
      set.delete(res);
      if (set.size === 0) clients.delete(key);
    }

    const timer = setInterval(() => {
      if (res.writableEnded) {
        cleanup();
        return;
      }
      try {
        res.write(': ping\n\n');
      } catch {
        cleanup();
      }
    }, pingMs);
    timer.unref?.();

    res.on('close', cleanup);
    res.on('error', cleanup);
    req?.on('close', cleanup);
    return cleanup;
  }

  function publish(userId, payload) {
    const key = Number(userId);
    const set = clients.get(key);
    if (!set || set.size === 0) return 0;
    const frame = `event: notification\ndata: ${JSON.stringify(payload)}\n\n`;
    let delivered = 0;
    for (const res of [...set]) {
      if (res.writableEnded) {
        set.delete(res);
        continue;
      }
      try {
        res.write(frame);
        delivered++;
      } catch {
        set.delete(res);
      }
    }
    if (set.size === 0) clients.delete(key);
    return delivered;
  }

  function count(userId) {
    if (userId === undefined) {
      let total = 0;
      for (const set of clients.values()) total += set.size;
      return total;
    }
    return clients.get(Number(userId))?.size ?? 0;
  }

  return { add, publish, count };
}
