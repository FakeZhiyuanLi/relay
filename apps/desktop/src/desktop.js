import { apps } from 'acde:apps'

const dock = document.getElementById('dock')

function show (list) {
  dock.replaceChildren(...list.map(app => {
    const button = document.createElement('button')
    button.type = 'button'
    button.textContent = app.label
    button.addEventListener('click', () => { apps.open(app.id).catch(error => console.error(error)) })
    return button
  }))
}

show(await apps.list())
apps.on('changed', event => show(event.apps))
// Tabby first: it takes a few seconds to start, and is then ready when a command arrives.
for (const id of ['tabby', 'relay-approve']) await apps.open(id).catch(error => console.error(error))
