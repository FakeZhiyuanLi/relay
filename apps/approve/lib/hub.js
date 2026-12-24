// Talks to the hub with the app's own token. On acdev 1.x the token stays in the backend; the page never gets it.

const TIMEOUT_MS = 8000

export class HubProblem extends Error {
  unsure = false // whether what was sent may have arrived all the same
}

export class Hub {
  #settings
  #run = null
  #messages = []
  #lastId = 0

  constructor (settings) { this.#settings = settings }

  async #ask (path, body) {
    let answer, data
    try {
      answer = await fetch(this.#settings.hub + path, {
        method: body ? 'POST' : 'GET',
        headers: { Authorization: `Bearer ${this.#settings.token}`, ...(body ? { 'Content-Type': 'application/json' } : {}) },
        ...(body ? { body: JSON.stringify(body) } : {}),
        redirect: 'error',
        signal: AbortSignal.timeout(TIMEOUT_MS)
      })
      data = await answer.json()
    } catch {
      throw Object.assign(new HubProblem(`The hub at ${this.#settings.hub} does not answer. Is relay running?`), { unsure: body !== undefined })
    }
    if (answer.ok) return data
    if (answer.status === 401) throw new HubProblem('The hub refused the token in approve-app.json. Write the file again with `relay app-config`.')
    if (answer.status === 403) throw new HubProblem('The token in approve-app.json cannot do this. Write the file again with `relay app-config`.')
    throw new HubProblem(`The hub refused it: ${data.error ?? data.message?.body ?? answer.status}`)
  }

  state () { return this.#ask('/state') }

  /** `kind` is "approve" or "answer". */
  async send (kind, body) { await this.#ask(`/${kind}`, body) }

  /** The run's approval requests and helps, reading only what is new since the last call. */
  async messages (run) {
    if (run !== this.#run) { this.#run = run; this.#messages = []; this.#lastId = 0 }
    for (;;) { // the hub sends a long log in pages
      const page = (await this.#ask(`/messages?after=${this.#lastId}`)).messages.filter(m => m.id > this.#lastId)
      if (page.length === 0) return this.#messages
      this.#messages.push(...page.filter(m => m.type === 'approve_request' || m.type === 'help'))
      this.#lastId = Math.max(...page.map(m => m.id))
    }
  }
}
