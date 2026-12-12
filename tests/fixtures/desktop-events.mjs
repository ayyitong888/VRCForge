const subscriptions = new Set();
export async function listen(name, callback) {
  const subscription = { name, callback };
  subscriptions.add(subscription);
  return () => subscriptions.delete(subscription);
}

export function callbacks(name = "vrcforge-backend-event") {
  return [...subscriptions].filter(item => item.name === name).map(item => item.callback);
}

export function deliver(payload) {
  for (const receive of callbacks()) receive({ payload });
}
