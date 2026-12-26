// A small server for tests/host.rs: prints its port, then does what each request's path says.
import { startup, listen, next, reply, print, exit } from 'relay:host';

startup();
print(String(listen('127.0.0.1', 0, 65536)));
const JSON_TYPE = '{"Content-Type": "application/json"}';
const held = [];

for (;;) {
  const text = await next(-1);
  const r = JSON.parse(text);
  if (r.target === '/hold') {
    held.push(r.id);
  } else if (r.target === '/held') {
    reply(r.id, 200, '{}', String(held.length));
  } else if (r.target === '/release') { // the last one first: replies need no order
    const n = held.length;
    while (held.length) reply(held.pop(), 200, '{}', `released ${held.length}`);
    reply(r.id, 200, '{}', String(n));
  } else if (r.target === '/twice') {
    reply(r.id, 201, '{"X-One": "1", "X-Bad": "a\\r\\nX-Two: 2"}', 'first');
    reply(r.id, 500, '{}', 'second');
  } else if (r.target === '/spin') {
    print('spinning');
    for (;;);
  } else if (r.target === '/throw') {
    const fail = () => { throw new RangeError('thrown on purpose'); };
    fail();
  } else if (r.target === '/exit') {
    exit(7);
  } else {
    reply(r.id, 200, JSON_TYPE, text);
  }
}
