// How the page reaches the hub: through the app's backend, which holds the token. The j8 build has another api.js.

async function call (path, options) {
  const answer = await fetch(path, options)
  const data = await answer.json()
  if (!answer.ok) throw new Error(data.error)
  return data
}

export const view = () => call('/api/view', { cache: 'no-store' })

export async function command (kind, asked) {
  const post = { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(asked) }
  return (await call(`/api/${kind}`, post)).command
}
