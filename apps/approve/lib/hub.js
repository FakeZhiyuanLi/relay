// Reads the hub with the read-only console token. On acdev 1.x the token stays in the backend; the page never gets it.

const TIMEOUT_MS = 8000

export class HubProblem extends Error {}

export class Hub {
  #settings
  #run = null
  #messages = []
  #lastId = 0

  constructor (settings) { this.#settings = settings }

  async #get (path) {
    let answer
    try {
      answer = await fetch(this.#settings.hub + path, {
        headers: { Authorization: `Bearer ${this.#settings.token}` }, redirect: 'error', signal: AbortSignal.timeout(TIMEOUT_MS)
      })
    } catch {
      throw new HubProblem(`The hub at ${this.#settings.hub} does not answer. Is relay running?`)
    }
    if (answer.status === 401) throw new HubProblem('The hub refused the token in approve-app.json. Write the file again with `relay app-config`.')
    if (!answer.ok) throw new HubProblem(`The hub answered ${answer.status}.`)
    return answer.json()
  }

  state () { return this.#get('/state') }

  /** The run's approval requests and helps, reading only what is new since the last call. */
  async messages (run) {
    if (run !== this.#run) { this.#run = run; this.#messages = []; this.#lastId = 0 }
    for (;;) { // the hub sends a long log in pages
      const page = (await this.#get(`/messages?after=${this.#lastId}`)).messages.filter(m => m.id > this.#lastId)
      if (page.length === 0) return this.#messages
      this.#messages.push(...page.filter(m => m.type === 'approve_request' || m.type === 'help'))
      this.#lastId = Math.max(...page.map(m => m.id))
    }
  }
}
