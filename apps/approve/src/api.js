// How the page reaches the hub: through the app's backend, which holds the token. The j8 build has another api.js.

async function call (path, options) {
  const answer = await fetch(path, options)
  const data = await answer.json()
  if (!answer.ok) throw Object.assign(new Error(data.error), { unsure: data.unsure === true })
  return data
}

export const view = () => call('/api/view', { cache: 'no-store' })

/** An error with `unsure` means that it may have arrived all the same. */
export const send = (kind, asked) =>
  call(`/api/${kind}`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(asked) })
    .catch(error => { throw 'unsure' in error ? error : Object.assign(error, { unsure: true }) })
