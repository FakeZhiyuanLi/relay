// The debate: one agent for each machine, talking only through the hub's log, decides how an upgrade should go. A port of
// relay/debate.py, function by function; what a debate is and why its rules are so is written there. Every text an agent
// reads (rules, tasks, refusals) is the same to the letter, except the words after "the answer is not one JSON object:".
import { utc_iso } from './protocol.js';
import { deepcopy, dumps, equal, get, has, is_dict, is_str, len, loads, max_by, obj, set, sorted, str, strip, truthy } from './py.js';

export const HUB = 'channel';
export const PHASES = ['facts', 'propose', 'challenge', 'answer', 'vote'];
const DO = ['update_restart', 'update', 'wait'];
const CLOCK = /(?<![\p{L}\p{N}_])([01]?\p{Nd}|2[0-3]):([0-5]\p{Nd})(?![\p{L}\p{N}_])/u; // Python's \b and \d know all of Unicode
const SAY = 1500, POINT = 800, WHEN = 200, MAX_FACTS = 12, MAX_POINTS = 4, MAX_GUARDS = 10;
const MAX_DEPTH = 20; // an answer nested deeper than this is no answer to any question here
const MOVED_MINUTES = 0.1; // what a moved service's users wait in all: two switches of a few seconds, as measured

const PLAN = '{"steps": [{"machine": "name", "do": "update_restart | update | wait", "when": "e.g. tonight 23:00 PST; a clock time unless it waits", "services": '
  + '{"service name": "down | up | to:machine"}, "why": "one or two sentences"}], "safeguards": [{"before": "the machine that must not start until the owner has '
  + 'confirmed this, or null", "what": "what to check or prepare"}]}';
const LIMITS = `Lengths, at most: say ${SAY} characters; when ${WHEN}; every other text ${POINT}; ${MAX_FACTS} facts; ${MAX_POINTS} points; ${MAX_GUARDS} safeguards. `
  + 'A plan has exactly one step for every machine, in the order they are handled.';
const FORMS = {
  facts: '{"say": "what matters most about your machine for this upgrade", "facts": ["one checkable fact each", "..."]}',
  propose: '{"say": "why this plan", "plan": ' + PLAN + ', "cites": ["fact ids it rests on"]}',
  challenge: '{"say": "your view of the plans as a whole", "points": [{"plan": "whose plan", "problem": "what goes wrong", "change": "what '
    + 'would fix it", "cites": ["fact ids"]}]}',
  answer: '{"say": "what you changed, or why not", "answers": [{"to": "point id", "accept": true, "because": "one or two sentences"}], '
    + '"plan": null, or your whole revised plan: ' + PLAN + ', "withdraw_for": null, or whose plan you now support instead of your own}',
  vote: '{"say": "why", "vote": "whose plan", "block": null, or {"plan": "whose", "because": "what it breaks on your machine", "cites": '
    + '["a fact id of your own machine"]}}',
};
const ASKS = {
  facts: 'Tell the others what they need to know about your machine. They see nothing of it otherwise.',
  propose: 'Propose a plan for the whole upgrade: every machine once, in the order they are handled. Everybody proposes at the same time.',
  challenge: 'Challenge the other plans where your knowledge says they are worse than they look, at most 4 points. Aim at what costs the most '
    + 'downtime or risk, also in the plan you like best. Give no points if you honestly have none; do not invent any.',
  answer: 'Answer every point raised against your plan. Accept what is right and change the plan; refuse what is wrong and say why. If '
    + 'another plan is now better than yours, withdraw yours for it.',
  vote: 'Vote for the plan that is best for all users together, not the one that is yours. Block a plan only if it breaks something on your machine.',
};

/** The hub does not take this answer; the text says why, and the agent answers again. */
export class Refused extends Error {}

const list = (v) => (Array.isArray(v) ? v : []);
/** v in list, for a list of strings: false for a value of any other kind. */
const among = (v, names) => is_str(v) && names.includes(v);

function text_of(v, what, limit, empty = false) {
  if (!is_str(v) || !(strip(v) || empty)) throw new Refused(`${what} must be text`);
  if (len(v) > limit) throw new Refused(`${what} is ${len(v)} characters long; at most ${limit}`);
  return strip(v);
}

export class Debate {
  constructor(store, run, clock) {
    Object.assign(this, { store, run, clock });
    this.load();
  }

  // ---------------------------------------------------------------- opening one

  /** What is wrong with a question's machines, or null. */
  static problem(machines) {
    const services = Object.values(machines).flatMap((m) => list(get(m, 'services')));
    if (Object.keys(machines).length < 2) return 'a debate needs two machines or more';
    if (new Set(services.map((s) => s.name)).size !== services.length) return 'two services have the same name';
    const lost = services.find((s) => list(get(s, 'can_go')).some((m) => !has(machines, m)));
    return lost ? `${lost.name} can go to a machine that is not in the debate` : null;
  }

  static open(store, run, question, machines, public_text, max_rounds, clock) {
    const problem = Debate.problem(machines);
    if (problem) throw new Error(problem);
    if (store.messages(run, 0, 1).length) throw new Error(`run ${run} is there already`);
    store.ensure_run(run, utc_iso(clock()), dumps({ kind: 'debate', machines: sorted(Object.keys(machines)) }));
    append(store, run, clock(), HUB, 'debate_open', question, { machines, public: public_text, max_rounds });
    return new Debate(store, run, clock);
  }

  _log(who, kind, body, data) {
    return append(this.store, this.run, this.clock(), who, kind, body, data);
  }

  // ---------------------------------------------------------------- the state, from the log

  load() {
    this.log = this.store.messages(this.run);
    if (!this.log.length || this.log[0].type !== 'debate_open') throw new Error(`run ${this.run} is not a debate`);
    const { body, data } = this.log[0];
    this.question = body;
    this.public = data.public;
    this.machines = data.machines;
    this.names = Object.keys(data.machines);
    this.max_rounds = data.max_rounds;
    this.facts = new Map();
    this.plans = new Map(); // author -> {plan, version, cites, estimate}
    this.points = new Map();
    this.gone = new Map(); // a plan that is out: why
    this.outcome = null;
    this.phase = PHASES[0];
    this.round = 0;
    this.spoken = new Map();
    this.votes = [];
    for (const m of this.log.slice(1)) this._apply(m);
  }

  _apply(m) {
    const who = m.from, { data } = m;
    if (who === HUB) {
      if (m.type === 'phase') {
        this.phase = data.phase;
        this.round = data.round;
        this.spoken = new Map();
        for (const [w, why] of Object.entries(get(data, 'dropped') || {})) this.gone.set(w, why);
      } else if (m.type === 'outcome') {
        this.outcome = data;
        this.phase = 'over';
      }
      return;
    }
    this.spoken.set(who, m);
    if (m.type === 'facts') for (const f of data.facts) this.facts.set(f.id, f.text);
    else if (m.type === 'propose') this.plans.set(who, { plan: data.plan, version: 1, cites: data.cites, estimate: data.estimate });
    else if (m.type === 'challenge') for (const p of data.points) this.points.set(p.id, { ...p, by: who, round: this.round, answer: null });
    else if (m.type === 'answer') {
      for (const a of data.answers) this.points.get(a.to).answer = a;
      if (get(data, 'plan')) {
        const old = this.plans.get(who);
        this.plans.set(who, { plan: data.plan, version: old.version + 1, cites: old.cites, estimate: data.estimate });
      }
      if (get(data, 'withdraw_for')) this.gone.set(who, `withdrawn for ${data.withdraw_for}'s`);
    } else if (m.type === 'vote') {
      if (this.phase === 'vote' && this.votes.length < this.round) this.votes.push(new Map());
      this.votes[this.votes.length - 1].set(who, data.vote);
    }
  }

  live() {
    return this.names.filter((w) => this.plans.has(w) && !this.gone.has(w));
  }

  /** The points against this author's plan that it has not answered yet. */
  open_points(author) {
    return Array.from(this.points.values()).filter((p) => p.plan === author && p.answer === null);
  }

  must_speak() {
    if (this.phase === 'over') return [];
    const who = this.names.filter((w) => !this.spoken.has(w));
    return this.phase === 'answer' ? who.filter((w) => this.live().includes(w)) : who; // only those with a plan that still stands
  }

  // ---------------------------------------------------------------- speaking

  /** Every text in an answer that is over its limit, so an agent can mend them all in one go. */
  static too_long(a, at = '') {
    if (Array.isArray(a)) return a.flatMap((v, i) => Debate.too_long(v, `${at}[${i + 1}]`));
    if (is_dict(a)) return Object.keys(a).flatMap((k) => Debate.too_long(a[k], at ? `${at}.${k}` : k));
    const limit = at === 'say' ? SAY : at.endsWith('.when') ? WHEN : POINT;
    return is_str(a) && len(a) > limit ? [`${at} is ${len(a)} characters long; at most ${limit}`] : [];
  }

  /** Take an agent's word for this phase. Throws Refused, with nothing logged but the refusal. */
  say(who, given) {
    let answer = given;
    if (!has(this.machines, who)) throw new Refused(`${who} is not in this debate`);
    try {
      if (is_str(answer)) answer = one_object(answer);
      if (!is_dict(answer)) throw new Refused('the answer must be a JSON object');
      if (too_deep(answer)) throw new Refused('the answer is nested too deeply');
      return this.store.transaction(() => {
        this.load();
        if (!this.must_speak().includes(who)) {
          throw new Refused('it is not your turn to speak: you have spoken in this phase, or the debate is over');
        }
        const long = Debate.too_long(answer);
        if (long.length) throw new Refused(long.slice(0, 12).join('; '));
        const [body, data] = this[`_take_${this.phase}`](who, answer);
        const msg = this._log(who, this.phase, body, data);
        this.load();
        if (!this.must_speak().length) this._next_phase();
        return msg;
      });
    } catch (e) {
      if (e instanceof Refused) this.store.reject(this.run, utc_iso(this.clock()), who, e.message, dumps(answer).slice(0, 1500));
      this.load(); // the state may hold what the database rolled back
      throw e;
    }
  }

  _cites(v, what) {
    if (!Array.isArray(v) || !v.length) {
      throw new Refused(`${what} must cite at least one fact id, for example ${this.facts.keys().next().value ?? 'rack1.1'}`);
    }
    const unknown = v.filter((x) => !is_str(x) || !this.facts.has(x));
    if (unknown.length) {
      throw new Refused(`${what} cites ${unknown.map(str).join(', ')}, which nobody told; the facts are ${Array.from(this.facts.keys()).join(', ')}`);
    }
    return Array.from(new Set(v));
  }

  _take_facts(who, a) {
    const facts = get(a, 'facts');
    if (!Array.isArray(facts) || !(facts.length >= 1 && facts.length <= MAX_FACTS)) throw new Refused(`facts must be a list of 1 to ${MAX_FACTS} texts`);
    return [text_of(get(a, 'say'), 'say', SAY), { facts: facts.map((f, i) => ({ id: `${who}.${i + 1}`, text: text_of(f, `fact ${i + 1}`, POINT) })) }];
  }

  _take_propose(who, a) {
    const plan = this.check_plan(get(a, 'plan'));
    return [text_of(get(a, 'say'), 'say', SAY), { plan, cites: this._cites(get(a, 'cites'), 'the plan'), estimate: this.estimate(plan) }];
  }

  _take_challenge(who, a) {
    const points = get(a, 'points');
    if (!Array.isArray(points) || points.length > MAX_POINTS) throw new Refused(`points must be a list of at most ${MAX_POINTS}`);
    const others = this.live().filter((x) => x !== who);
    const out = points.map((p, n) => {
      const i = n + 1;
      if (!is_dict(p) || !among(get(p, 'plan'), others)) {
        throw new Refused(`point ${i}: plan must be another machine's plan that still stands: ${others.join(', ') || 'none'}`);
      }
      return { id: `${who}-r${this.round}.${i}`, plan: p.plan, problem: text_of(get(p, 'problem'), `point ${i}: problem`, POINT),
        change: text_of(get(p, 'change'), `point ${i}: change`, POINT), cites: this._cites(get(p, 'cites'), `point ${i}`) };
    });
    return [text_of(get(a, 'say'), 'say', SAY), { points: out }];
  }

  _take_answer(who, a) {
    const asked = sorted(this.open_points(who).map((p) => p.id));
    const answers = get(a, 'answers');
    if (!Array.isArray(answers) || !answers.every((x) => is_dict(x) && is_str(get(x, 'to'))) || !equal(sorted(answers.map((x) => x.to)), asked)) {
      throw new Refused(`answers must take up each of these points once: ${asked.join(', ') || 'none (an empty list)'}`);
    }
    const out = answers.map((x) => {
      if (typeof get(x, 'accept') !== 'boolean') throw new Refused(`the answer to ${x.to}: accept must be true or false`);
      return { to: x.to, accept: x.accept, because: text_of(get(x, 'because'), `the answer to ${x.to}: because`, POINT) };
    });
    const data = { answers: out, plan: null, withdraw_for: null };
    const other = get(a, 'withdraw_for');
    if (truthy(other)) {
      if (other === who || !among(other, this.live())) throw new Refused('withdraw_for must name another plan that still stands');
      data.withdraw_for = other;
    } else if (truthy(get(a, 'plan'))) {
      data.plan = this.check_plan(a.plan);
      data.estimate = this.estimate(data.plan);
    } else if (out.some((x) => x.accept)) {
      throw new Refused('you accepted a point, so give the whole revised plan (or withdraw yours)');
    }
    return [text_of(get(a, 'say'), 'say', SAY), data];
  }

  _take_vote(who, a) {
    if (!among(get(a, 'vote'), this.live())) throw new Refused(`vote must name a plan that still stands: ${this.live().join(', ')}`);
    let block = get(a, 'block');
    if (truthy(block)) {
      if (!is_dict(block) || !among(get(block, 'plan'), this.live())) throw new Refused('block.plan must name a plan that still stands');
      if (block.plan === a.vote) throw new Refused('you cannot vote for a plan and block it');
      const cites = this._cites(get(block, 'cites'), 'the block');
      if (!cites.some((c) => c.slice(0, c.lastIndexOf('.')) === who)) throw new Refused('a block must rest on a fact of your own machine');
      block = { plan: block.plan, because: text_of(get(block, 'because'), 'block.because', POINT), cites };
    } else block = null;
    return [text_of(get(a, 'say'), 'say', SAY), { vote: a.vote, block }];
  }

  // ---------------------------------------------------------------- the hub's checks and sums

  _services(m) {
    return list(get(this.machines[m], 'services'));
  }

  /** The plan, tidied; refused if the machines could not carry it out. */
  check_plan(plan) {
    const steps = is_dict(plan) ? get(plan, 'steps') : null;
    if (!Array.isArray(steps) || !steps.every(is_dict)) throw new Refused('plan.steps must be a list of steps');
    if (!steps.every((s) => is_str(get(s, 'machine'))) || !equal(sorted(steps.map((s) => s.machine)), sorted(this.names))) {
      throw new Refused(`the plan must have exactly one step for each of ${this.names.join(', ')}`);
    }
    const out = steps.map((s) => this._step(s));
    const guards = truthy(get(plan, 'safeguards')) ? plan.safeguards : [];
    if (!Array.isArray(guards) || guards.length > MAX_GUARDS) throw new Refused(`plan.safeguards must be a list of at most ${MAX_GUARDS}`);
    const busy = out.filter((s) => s.do !== 'wait').map((s) => s.machine);
    return { steps: out, safeguards: guards.map((g) => safeguard(g, busy)) };
  }

  _step(s) {
    const m = s.machine, what_to_do = get(s, 'do');
    if (!among(what_to_do, DO)) throw new Refused(`${m}: do must be one of ${DO.join(', ')}`);
    const mine = new Map(this._services(m).map((x) => [x.name, x]));
    const fate = truthy(get(s, 'services')) ? s.services : {};
    if (!is_dict(fate) || Object.keys(fate).some((n) => !mine.has(n))) {
      throw new Refused(`${m}: services may name only its own: ${Array.from(mine.keys()).join(', ') || 'none'}`);
    }
    for (const [name, what] of Object.entries(fate)) {
      if (is_str(what) && what.startsWith('to:')) {
        if (what_to_do === 'wait') throw new Refused(`${m}: nothing needs to move while it waits`);
        const can_go = list(get(mine.get(name), 'can_go'));
        if (!can_go.includes(what.slice(3))) {
          throw new Refused(`${name} cannot move to ${what.slice(3)}: it can go to ${can_go.join(', ') || 'no other machine'}`);
        }
      } else if (!among(what, ['down', 'up'])) throw new Refused(`${m}: ${name} must be down, up or to:machine`);
      else if (what === 'up' && what_to_do === 'update_restart') {
        throw new Refused(`${name} cannot stay up on ${m} while ${m} restarts: it is down, or it moves`);
      }
    }
    const missing = sorted(Array.from(mine.keys()).filter((n) => !has(fate, n)));
    if (what_to_do === 'update_restart' && missing.length) {
      throw new Refused(`${m} restarts, so say what happens to each of its services: ${missing.join(', ')} missing`);
    }
    if (what_to_do !== 'wait' && !CLOCK.test(str(get(s, 'when', '')))) {
      throw new Refused(`${m}: when must name a clock time, for example "tonight 23:00 PST"`);
    }
    return { machine: m, do: what_to_do, when: text_of(truthy(get(s, 'when')) ? s.when : '', `${m}: when`, WHEN, what_to_do === 'wait'),
      services: obj(Array.from(mine.keys()).filter((n) => has(fate, n)).map((n) => [n, fate[n]])), why: text_of(get(s, 'why'), `${m}: why`, POINT) };
  }

  /** How long each service would be down, from the machines' measured restarts. Sums for the debate, not a promise. */
  estimate(plan) {
    const down = {};
    for (const s of plan.steps) {
      for (const x of this._services(s.machine)) {
        const fate = get(s.services, x.name, '');
        const minutes = s.do === 'wait' ? 0 : fate.startsWith('to:') ? MOVED_MINUTES
          : s.do === 'update_restart' ? get(this.machines[s.machine], 'restart_minutes', 0) : get(x, 'update_minutes', 0);
        if (minutes) set(down, x.name, round1(minutes));
      }
    }
    const open = new Set(this.names.flatMap((m) => this._services(m)).filter((x) => truthy(get(x, 'public'))).map((x) => x.name));
    const sum = (rows) => round1(rows.reduce((t, [, v]) => t + v, 0));
    return { down, total: sum(Object.entries(down)), public: sum(Object.entries(down).filter(([k]) => open.has(k))),
      waiting: plan.steps.filter((s) => s.do === 'wait').map((s) => s.machine) };
  }

  _next_phase() {
    if (this.phase === 'facts') return this._enter('propose', 0);
    if (this.phase === 'propose') return this._enter('challenge', 1);
    if (this.phase === 'challenge') return this._enter('answer', this.round);
    if (this.phase === 'answer') return this._enter('vote', this.round);
    const votes = Array.from(this.votes[this.votes.length - 1]), live = this.live();
    const tally = new Map(live.map((p) => [p, sorted(votes.filter(([, v]) => v === p).map(([w]) => w))]));
    const blocks = Array.from(this.spoken).filter(([, m]) => truthy(get(m.data, 'block'))).map(([w, m]) => ({ by: w, ...m.data.block }));
    const best = max_by(live, (p) => [tally.get(p).length, -this.names.indexOf(p)]);
    const result = { votes: obj(Array.from(tally).filter(([, v]) => v.length)), blocks, rounds: this.round };
    if (tally.get(best).length >= this._needed() && !blocks.some((b) => b.plan === best)) {
      this._log(HUB, 'outcome', `Agreed on ${best}'s plan.`, { agreed: true, plan: best, ...result });
    } else if (this.round >= this.max_rounds) {
      this._log(HUB, 'outcome', `No agreement after ${this.round} rounds. The person decides.`, { agreed: false, plan: null, ...result });
    } else {
      return this._enter('challenge', this.round + 1, obj(live.filter((p) => !tally.get(p).length).map((p) => [p, 'nobody voted for it'])), result);
    }
    this.load();
  }

  _needed() {
    return Math.max(2, this.names.length - 1);
  }

  _enter(phase, round, dropped = {}, result = null) {
    this._log(HUB, 'phase', round ? `${phase}, round ${round}` : phase, { phase, round, dropped, result });
    this.load();
    if (phase === 'answer' && !this.live().some((w) => this.open_points(w).length)) this._enter('vote', round); // nobody challenged anything
  }

  // ---------------------------------------------------------------- what an agent is asked

  rules(who) {
    const places = obj(this.names.map((m) => [m, obj(this._services(m).map((s) => [s.name, truthy(get(s, 'can_go')) ? s.can_go : 'cannot move']))]));
    return `You are the agent of ${who}, one of ${this.names.length} machines: ${this.names.join(', ')}. Each has one agent. You talk to the others only `
      + `through the hub, in phases; in each phase everybody speaks once, and nobody sees the others' words before all have spoken.\n\n`
      + `THE QUESTION\n${this.question}\n\n`
      + `WHAT EVERYBODY KNOWS\n${this.public}\n`
      + `Services and where each could move: ${dumps(places)}\n\n`
      + `HOW IT GOES\n1 facts: tell the others about your machine. 2 propose: everybody proposes a plan for all machines. Then up to ${this.max_rounds} rounds of `
      + `3 challenge, 4 answer, 5 vote. A plan wins with ${this._needed()} of ${this.names.length} votes and no block; plans without a vote drop out. `
      + `Without a winner, the person decides.\n`
      + `The hub refuses a plan the machines cannot carry out and a point that rests on facts nobody told. It works out the minutes each `
      + `service would be down in every plan; it has no opinion.\n`
      + `Aim: the least downtime for the people who use the services, without leaving a machine at risk. Being persuaded by a good `
      + `reason is a success, and so is holding out against a bad one. Do not agree only to be agreeable. Use only facts you were given or were `
      + `told; when you are not sure, say so.\n\n`
      + `WHAT ONLY YOU KNOW (${who})\n` + list(get(this.machines[who], 'facts')).map((f) => `- ${f}`).join('\n');
  }

  /** What `who` is asked now, with everything said so far (an agent keeps no memory). null: not its turn. */
  ask(who) {
    if (!this.must_speak().includes(who)) return null;
    const start = Math.max(0, ...this.log.filter((m) => m.type === 'phase').map((m) => m.id));
    const parts = [this.rules(who)];
    const said = this.log.slice(1).filter((m) => m.id <= start).map((m) => this.told(m)).filter((x) => x);
    if (said.length) parts.push('WHAT WAS SAID\n' + said.join('\n\n'));
    let task = `NOW: ${this.phase}` + (this.round ? ` (round ${this.round} of ${this.max_rounds})` : '') + `\n${ASKS[this.phase]}`;
    if (this.phase === 'challenge' || this.phase === 'vote') {
      task += '\nPlans that stand: ' + this.live().map((w) => {
        const { version, estimate } = this.plans.get(w);
        return `${w} (version ${version}, ${sum_line(estimate)})`;
      }).join('; ');
    }
    if (this.phase === 'answer') {
      task += '\nPoints against your plan: ' + (this.open_points(who).map((p) => p.id).join('; ') || 'none; answers is an empty list');
    }
    parts.push(`${task}\nAnswer with exactly one JSON object: ${FORMS[this.phase]}\n${LIMITS}`);
    return parts.join('\n\n');
  }

  /** A logged message as the agents read it. */
  told(m) {
    const who = m.from, d = m.data;
    if (who === HUB) {
      if (m.type !== 'phase' || !(truthy(get(d, 'dropped')) || truthy(get(d, 'result')))) return '';
      const r = d.result || {};
      return '[hub] Votes: ' + Object.entries(get(r, 'votes') || {}).map(([p, v]) => `${p} has ${v.join(', ')}`).join('; ')
        + list(get(r, 'blocks')).map((b) => `. ${b.by} blocks ${b.plan}: ${b.because} (${b.cites.join(', ')})`).join('')
        + (truthy(d.dropped) ? `. Out: ${Object.keys(d.dropped).join(', ')}` : '') + '. No plan has enough votes yet.';
    }
    const lines = [`[${who}] ${m.body}`];
    if (m.type === 'facts') lines.push(...d.facts.map((f) => `  ${f.id}: ${f.text}`));
    if (get(d, 'plan')) lines.push(`  ${who}'s plan${m.type === 'answer' ? ' (revised)' : ''} [${sum_line(d.estimate)}]`, ...plan_lines(d.plan));
    for (const p of list(get(d, 'points'))) lines.push(`  ${p.id} against ${p.plan}'s plan: ${p.problem} Change: ${p.change} (${p.cites.join(', ')})`);
    for (const a of list(get(d, 'answers'))) lines.push(`  to ${a.to}: ${a.accept ? 'accepted' : 'refused'}: ${a.because}`);
    if (get(d, 'withdraw_for')) lines.push(`  withdraws its plan for ${d.withdraw_for}'s`);
    if (get(d, 'vote')) lines.push(`  votes for ${d.vote}'s plan` + (get(d, 'block') ? `; blocks ${d.block.plan}'s` : ''));
    return lines.join('\n');
  }

  /** The whole state as plain data, for the comparison with the Python. */
  snapshot() {
    return deepcopy({ facts: obj(this.facts), plans: obj(this.plans), points: obj(this.points), gone: obj(this.gone), outcome: this.outcome,
      phase: this.phase, round: this.round, votes: this.votes.map(obj), live: this.live(), must_speak: this.must_speak() });
  }
}

function append(store, run, ts, who, type, body, data) {
  return store.append(run, utc_iso(ts), ts, { from: who, to: ['all'], type, re: null, body, data, why: '', expects: null, reasoning: '' });
}

function safeguard(g, busy) {
  if (!is_dict(g)) return text_of(g, 'a safeguard', POINT);
  const before = get(g, 'before');
  if (before !== null && !among(before, busy)) {
    throw new Refused(`a safeguard's before must be null or a machine that is updated: ${busy.join(', ')}`);
  }
  return { before, what: text_of(get(g, 'what'), "a safeguard's what", POINT) };
}

const sum_line = (e) => `${short(e.total)} service-minutes down, ${short(e.public)} of them public`
  + (e.waiting.length ? `; still waiting: ${e.waiting.join(', ')}` : '');

function plan_lines(plan) {
  const out = plan.steps.map((s, i) => {
    const svc = Object.entries(s.services).map(([n, w]) => `${n} ${w.startsWith('to:') ? 'to ' + w.slice(3) : w}`).join(', ');
    return `    ${i + 1}. ${s.machine}: ${s.do.replaceAll('_', ' and ')}` + (s.when ? `, ${s.when}` : '') + (svc ? ` [${svc}]` : '') + `. ${s.why}`;
  });
  return [...out, ...plan.safeguards.map((g) => `    Safeguard: ${is_str(g) ? g
    : (g.before ? `Before ${g.before} starts, confirmed by the owner: ` : '') + g.what}`)];
}

/** Python's round(x, 1): the nearest tenth of the number as it is stored, and the even one of two that are as near. */
export function round1(x) {
  const tie = Number.isInteger(x * 4) && !Number.isInteger(x * 2); // .25 and .75, the only exact halves of a tenth
  if (!tie) return Number(x.toFixed(1));
  const low = Math.floor(x * 10);
  return (low % 2 === 0 ? low : low + 1) / 10;
}

/** Python's f"{x:g}": six digits, no zeros at the end. */
export function short(x) {
  if (x === 0) return '0';
  const [digits, exp] = x.toExponential(5).split('e'), e = Number(exp);
  if (e >= -4 && e < 6) return String(Number(x.toPrecision(6)));
  return `${Number(digits)}e${e < 0 ? '-' : '+'}${String(Math.abs(e)).padStart(2, '0')}`;
}

/** The answer's one JSON object, also inside a code fence. A closing bracket too many does no harm; more words would be lost. */
function one_object(text) {
  let t = strip(text);
  if (t.startsWith('```')) {
    const first = t.indexOf('\n');
    t = first < 0 ? t : t.slice(first + 1);
    const last = t.lastIndexOf('```');
    t = last < 0 ? t : t.slice(0, last);
  }
  const end = t.startsWith('{') ? end_of_object(t) : t.length;
  let out;
  try {
    out = loads(t.slice(0, end));
  } catch (e) {
    throw new Refused(`the answer is not one JSON object: ${e.message}`);
  }
  if (/[^ \n\t}\]]/.test(t.slice(end))) throw new Refused('the answer is not one JSON object: there is more text after it');
  if (!is_dict(out)) throw new Refused('the answer must be a JSON object');
  return out;
}

/** Where the object that `t` starts with ends: after the bracket that closes it (the whole text when none does). */
function end_of_object(t) {
  let depth = 0;
  for (let i = 0; i < t.length; i++) {
    const c = t[i];
    if (c === '"') {
      for (i++; i < t.length && t[i] !== '"'; i++) if (t[i] === '\\') i++;
    } else if (c === '{' || c === '[') depth++;
    else if ((c === '}' || c === ']') && --depth === 0) return i + 1;
  }
  return t.length;
}

function too_deep(v) {
  for (let level = [v], depth = 0; level.length; depth++) {
    if (depth > MAX_DEPTH) return true;
    level = level.flatMap((x) => (x !== null && typeof x === 'object' ? Object.values(x).filter((y) => y !== null && typeof y === 'object') : []));
  }
  return false;
}
