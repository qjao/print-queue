const $ = id => document.getElementById(id)
const page = $('page'), dialog = $('dialog'), tip = $('tip')
const ticked = new Set()  // ids of the ticked queue items
let queue = [], filament = {}, colours = {}, studio = '', power = '', timer, reasons = [], costs = {}, sending = false, store = ''
const STARTING = 'Starting Bambu Studio on the server. This can take a minute…'

// Building blocks. Text always goes in as text, never as HTML: titles come from the shop.
function h(tag, props = {}, ...children) {
  const el = Object.assign(document.createElement(tag), props)
  for (const [name, value] of Object.entries(props)) if (name.includes('-')) el.setAttribute(name, value)
  el.append(...children.flat().filter(child => child !== null && child !== undefined && child !== false && child !== ''))
  return el
}
const button = (text, onclick, className = '') => h('button', { type: 'button', className, onclick }, text)
const ICONS = {
  tick: 'M4 12.5l5.5 5.5L20 7',
  cross: 'M6 6l12 12M18 6L6 18',
  print: 'M7 8V3h10v5M7 17H4V8h16v9h-3M7 14h10v7H7z',
  bin: 'M4 7h16M9 7V4h6v3M6.5 7l1 13h9l1-13M10 11v5.5M14 11v5.5',
  open: 'M14 4h6v6M20 4l-9 9M18 14v6H4V6h6',
  undo: 'M9 14L4 9l5-5M4 9h10a6 6 0 0 1 0 12h-3',
  queue: 'M9 6h11M9 12h11M9 18h11M4 6h.01M4 12h.01M4 18h.01',
  printer: 'M4 3h16v18H4zM4 8h16M12 8v4M9.5 12h5M8 17.5h8',
  parts: 'M4 4h7v7H4zM13 13h7v7h-7zM16.5 4v7M13 7.5h7M4 16.5h7',
  orders: 'M6 8h12l1 13H5zM9 8V6a3 3 0 0 1 6 0v2',
  stock: 'M3 8l9-5 9 5v8l-9 5-9-5zM3 8l9 5 9-5M12 13v8',
  filament: 'M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18M12 9a3 3 0 1 0 0 6 3 3 0 0 0 0-6M21 12v9h-9',
  models: 'M4 4h6v6H4zM14 4h6v6h-6zM4 14h6v6H4zM14 14h6v6h-6z',
  stats: 'M5 20v-8M12 20V4M19 20v-5',
  settings: 'M4 7h9M19 7h1M4 17h1M11 17h9M16 4.5a2.5 2.5 0 1 0 0 5 2.5 2.5 0 0 0 0-5M8 14.5a2.5 2.5 0 1 0 0 5 2.5 2.5 0 0 0 0-5',
  more: 'M5 12h.01M12 12h.01M19 12h.01',
  refresh: 'M20 11a8 8 0 1 0-2.3 6.3M20 5v6h-6',
}
function icon(name) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg'), path = document.createElementNS(svg.namespaceURI, 'path')
  svg.setAttribute('viewBox', '0 0 24 24')
  svg.setAttribute('aria-hidden', 'true')
  path.setAttribute('d', ICONS[name])
  svg.append(path)
  return svg
}
const labelled = (name, text, onclick, className = '') => h('button', { type: 'button', className: `withicon ${className}`, onclick }, icon(name), text)
const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`
const day = date => new Date(date).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric' })
const sum = (list, value) => list.reduce((total, x) => total + (value(x) || 0), 0)
const capital = text => text.charAt(0).toUpperCase() + text.slice(1)
const dot = hex => h('span', { className: 'dot', style: hex ? `background:${hex}` : 'border-style:dashed' })
const channel = name => ({ ebay: 'eBay', web: 'Online store', reprint: 'Reprint', stock: 'Stock', oneoff: 'One-off' })[name] || name
const money = (value, currency) => value.toLocaleString('en-GB', { style: 'currency', currency: currency || 'GBP' })
const pieces = items => sum(items, i => i.quantity), income = items => sum(items, i => i.quantity * i.price)
// Costs from the settings: of printing one item, and all that one item sold in an order of 'many' brings in and costs
const printParts = i => ({ filament: -(i.grams || 0) / 1000 * costs.filament_kg, power: -(i.minutes || 0) / 60 * costs.power_watts / 1000 * costs.power_kwh, wear: -(i.minutes || 0) / 60 * costs.printer_hour })
const total = parts => sum(Object.values(parts), value => value), printCost = i => -total(printParts(i))
const shopOf = i => i.channel === 'ebay' ? 'ebay' : 'web'
const saleParts = (i, many) => ({ price: i.price, postage: i.postage / many, fee: -(i.price + i.postage / many) * costs[`fee_${shopOf(i)}`] / 100, fixed: -costs[`fee_${shopOf(i)}_fixed`] / many, label: -i.shipping / many, packaging: -costs.packaging / many, ...printParts(i) })
const net = (i, many) => total(saleParts(i, many))
const failures = i => sum(i.events.filter(e => e.event === 'failed'), e => e.copies)
const costsKnown = () => Object.entries(costs).some(([key, value]) => value && !['handling_days', 'day_start', 'day_end'].includes(key))
/** What a whole order brings in and costs, with its failed prints. */
function orderParts(lines) {
  const parts = {}
  for (const i of lines) for (const [key, value] of Object.entries(saleParts(i, pieces(lines)))) parts[key] = (parts[key] || 0) + i.quantity * value
  return { ...parts, failed: -sum(lines, i => failures(i) * printCost(i)) }
}

function profitDialog(lines) {
  const first = lines[0], parts = orderParts(lines), shop = shopOf(first), sold = lines.filter(i => i.quantity), many = pieces(lines), failed = sum(lines, failures)
  const time = duration(sum(sold, i => i.quantity * i.minutes)), cash = value => money(value, first.currency)
  const text = { price: plural(many, 'item'), postage: 'Postage paid by the customer', fee: `${channel(shop)} fees, ${costs[`fee_${shop}`]}% of ${cash(parts.price + parts.postage)}`, fixed: `${channel(shop)} fixed fee`,
    label: first.shipping_from === 'average' ? 'Shipping label: not bought yet, so your average' : 'Shipping label', packaging: 'Packaging material', filament: `Filament, ${weight(sum(sold, i => i.quantity * i.grams))} at ${cash(costs.filament_kg)} per kg`, power: `Electricity, ${time}`, wear: `Printer wear, ${time}`, failed: plural(failed, 'failed print') }
  const empty = [[!costs.filament_kg, 'filament'], [!(costs.power_watts && costs.power_kwh), 'electricity'], [!costs.printer_hour, 'printer wear'], [!costs.packaging, 'packaging'], [!(costs[`fee_${shop}`] || costs[`fee_${shop}_fixed`]), `${channel(shop)} fees`]].filter(([missing]) => missing).map(([, what]) => what)
  const row = (name, value, tag = 'td') => h('tr', {}, h(tag, { className: 'wrap' }, name), h(tag, { className: 'number' }, cash(value)))
  show(`Profit of ${first.order_name}`, [h('table', { className: 'sums' }, h('tbody', {}, Object.keys(text).filter(key => Math.abs(parts[key]) > 1e-9).map(key => row(text[key], parts[key]))), h('tfoot', {}, row('Profit', total(parts), 'th'))),
    sold.some(i => i.grams === null || i.grams === undefined) && h('p', { className: 'soft' }, 'The weight of some items is not known, so their filament is missing here.'),
    !first.shipping_from && h('p', { className: 'soft' }, 'No label was bought in Shopify for this order, so its cost is missing here.'),
    empty.length > 0 && h('p', { className: 'soft' }, `Not counted, because it is empty in Settings: ${empty.join(', ')}.`),
    h('p', { className: 'soft' }, 'Weights and times are estimates from slicing.')].filter(Boolean), [])
}
const manual = item => ['reprint', 'stock', 'oneoff'].includes(item.channel)

function duration(minutes) {
  if (minutes < 60) return `${Math.round(minutes)} min`
  const hours = Math.floor(minutes / 60), rest = Math.round(minutes % 60)
  return minutes >= 6000 || !rest ? `${Math.round(minutes / 60)} h` : `${hours} h ${rest} min`
}
const weight = grams => grams >= 1000 ? `${(grams / 1000).toFixed(1)} kg` : `${Math.round(grams)} g`

function say(text, bad) {
  const status = $('status')
  status.replaceChildren(text)
  if (status.matches(':popover-open')) status.hidePopover()  // shown again, so that it is above a dialog
  if (text) status.showPopover()
  clearTimeout(timer)
  if (!bad) timer = setTimeout(() => { if (status.matches(':popover-open')) status.hidePopover() }, 9000)
}
$('status').onclick = () => say('')

async function call(url, body) {
  const options = body && { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }
  const reply = await fetch(url, options).catch(() => { throw Error('The app is not running. Start Print Queue again.') })
  const data = await reply.json()
  if (!reply.ok) throw Error(data.error)
  return data
}

/** Replace the page's content, but leave the keyboard focus where it was. */
function draw(...content) {
  const name = el => el.getAttribute('aria-label') || el.textContent
  const last = page.contains(document.activeElement) && name(document.activeElement)
  page.replaceChildren(...content)
  if (last) [...page.querySelectorAll('button, input')].find(el => name(el) === last)?.focus({ preventScroll: true })
}

/** Run an action with its button switched off, and show what went wrong if it fails. */
async function run(el, work) {
  if (el) el.disabled = true
  try { return await work() } catch (e) { say(e.message, true) } finally { if (el) el.disabled = false }
}

function show(title, content, buttons, wide) {
  dialog.className = wide ? 'wide' : ''
  dialog.replaceChildren(h('h2', {}, title), ...content, h('div', { className: 'foot' }, buttons, button('Close', () => dialog.close(), 'push')))
  if (!dialog.open) dialog.showModal()
}

// Previews: the picture saved in the 3MF file, tinted to the sold colour
const tinted = new Map()
function tint(img, hex, size) {
  const canvas = h('canvas', { width: size, height: size }), draw = canvas.getContext('2d')
  draw.drawImage(img, 0, 0, size, size)
  const picture = draw.getImageData(0, 0, size, size), px = picture.data
  const colour = [1, 3, 5].map(i => 38 + parseInt(hex.slice(i, i + 2), 16) * 217 / 255)  // black stays visible
  let brightest = 1
  for (let i = 0; i < px.length; i += 4) if (px[i + 3] > 200) brightest = Math.max(brightest, px[i] + px[i + 1] + px[i + 2])
  for (let i = 0; i < px.length; i += 4) {
    const light = (px[i] + px[i + 1] + px[i + 2]) / brightest
    for (let c = 0; c < 3; c++) px[i + c] = colour[c] * light
  }
  draw.putImageData(picture, 0, 0)
  return canvas.toDataURL()
}

function picture(item, size = 160) {
  if (!item.stamp) return h('div', { className: 'thumb none' }, '?')
  const img = h('img', { className: 'thumb', alt: '', loading: 'lazy' })
  const plate = item.pick?.plate || item.plate || 1, key = [item.file, item.stamp, plate, item.hex, size].join('|')
  if (item.hex) img.addEventListener('load', () => { if (!tinted.has(key)) tinted.set(key, tint(img, item.hex, size)); img.src = tinted.get(key) }, { once: true })
  img.onerror = () => img.replaceWith(h('div', { className: 'thumb none' }, '?'))
  img.src = tinted.get(key) || `/preview?file=${encodeURIComponent(item.file)}&plate=${plate}&v=${item.stamp}`
  return img
}

const peek = item => h('button', { type: 'button', className: 'peek', 'aria-label': `Preview of ${item.title || item.label}`, disabled: !item.stamp, onclick: () =>
  show(item.label || item.title, [picture(item, 512), h('p', { className: 'soft wrap', style: 'margin-top:10px' },
    [item.file, item.minutes && `about ${duration(item.minutes)}, ${weight(item.grams)}`].filter(Boolean).join(' · '))], []) }, picture(item))

// Photos of finished prints, and printing without Bambu Studio
const photo = job => h('button', { type: 'button', className: 'peek', 'aria-label': 'Photo of the finished print', onclick: () =>
  show('Finished print', [h('img', { className: 'photo', alt: 'The finished print on the bed', src: `/photo/${job}.jpg` })], [], true) }, h('img', { className: 'thumb cover', alt: '', loading: 'lazy', src: `/photo/${job}.jpg` }))

function printerDialog(items) {
  if (machine.busy) return say('The printer is busy.', true)
  const warn = h('div'), look = h('div', { className: 'photo none' }), copies = sum(items, i => i.left)
  let taken = 0
  const go = button(`Print ${copies} now`, () => run(go, async () => {
    await call('/api/print', { ids: items.map(i => i.id), taken })
    items.forEach(i => ticked.delete(i.id))
    dialog.close()
    say('Slicing. The printer starts by itself in a minute or two.')
    await watch()
    if (currentPage() === 'queue') drawQueue()
  }), 'main')
  const again = button('New photo', async () => {
    go.disabled = again.disabled = true
    look.replaceChildren('Taking a photo of the bed…')
    try {
      const answer = await call('/api/bed', { ids: items.map(i => i.id) })
      taken = answer.taken
      warn.replaceChildren(...answer.warnings.map(text => h('p', { className: 'bad wrap', style: 'margin-top:12px' }, text)))
      look.replaceChildren(h('img', { className: 'photo', alt: 'The bed now', src: `/bed?${taken}` }))
      go.disabled = false
    } catch (e) { look.replaceChildren(e.message) }
    again.disabled = false
  })
  show('Is the bed clear?', [look, h('p', { style: 'margin-top:12px' }, `${items.map(i => `${i.left} × ${i.label || i.title}, ${i.colour || 'fixed colours'} (${i.order_name})`).join('; ')}. What does not fit on one plate stays in the queue.`), warn], [go, again], true)
  again.click()
}

/** Ask why something failed, and how many if there are several. */
function failDialog(title, copies, send) {
  const many = h('input', { type: 'number', min: 1, max: copies, value: 1 })
  const answer = reason => { const el = button(reason, () => run(el, async () => {
    await send(reason, Number(many.value))
    dialog.close()
    await showQueue()
  })); return el }
  show(title, [copies > 1 && h('label', {}, 'How many failed?', many),
    h('p', {}, 'Why? Your answer saves it.'), h('div', { className: 'bar' }, reasons.map(answer))].filter(Boolean), [])
}

function sentDialog(items) {
  const tracking = h('input', { autocomplete: 'off' }), company = h('input', { placeholder: 'For example: Royal Mail', autocomplete: 'off' })
  const notify = h('input', { type: 'checkbox', checked: items[0].channel !== 'ebay' })
  const go = button('Mark as sent', () => run(go, async () => {
    await call('/api/sent', { order_id: items[0].order_id, tracking: tracking.value, company: company.value, notify: notify.checked })
    dialog.close()
    say(`${items[0].order_name} is marked as sent.`)
    await showQueue()
  }), 'main')
  show(`Send ${items[0].order_name}`, [h('p', {}, 'This marks the whole order as sent in Shopify.'), h('label', {}, 'Tracking number (optional)', tracking), h('label', {}, 'Carrier (optional)', company),
    h('label', { className: 'tickline' }, notify, 'Let Shopify email the customer')], [go])
}

// Queue
const open = (ids, el) => run(el, async () => {
  say(power === 'stopped' ? STARTING : 'Opening…', true)
  const { note } = await call('/api/open', { ids })
  if (power === 'stopped') showStudio()
  ids.forEach(id => ticked.delete(id))
  say(note)
  if (studio) $('status').append(' ', h('a', { href: studio, target: 'studio' }, 'Show Bambu Studio'))
  if (location.hash === '#queue' || !location.hash) await showQueue()
})
const mark = (ids, event, el) => run(el, async () => {
  await call('/api/mark', { ids, event })
  ids.forEach(id => ticked.delete(id))
  await showQueue()
})

function age(item) {
  const days = Math.floor((Date.now() - new Date(item.date)) / 864e5)
  return days < 1 ? 'today' : days === 1 ? 'yesterday' : `${days} days ago`
}

const weekday = date => new Date(`${date}T12:00`).toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric', month: 'short' })

const count = (item, event) => sum(item.events.filter(e => e.event === event), e => e.copies)
const pick = item => { ticked[ticked.has(item.id) ? 'delete' : 'add'](item.id); drawQueue() }

/** One print to do. A click anywhere on it ticks it. */
function jobRow(item) {
  const failed = item.events.filter(e => e.event === 'failed').length, on = ticked.has(item.id)
  const made = count(item, 'printed') + count(item, 'stock'), spare = Math.min(item.left, item.stock), what = `${item.title}, ${item.variant}, ${item.order_name}`
  const acts = h('div', { className: 'acts' })
  const quick = (name, text, short, work) => {
    const el = h('button', { type: 'button', className: `icon ${name}`, title: text, 'aria-label': `${text}: ${what}`, onclick: () => work(el) }, icon(name), h('span', { className: 'word' }, short))
    acts.append(el)
  }
  const choose = el => run(el, () => partsDialog(item, { from: item.id, replace: true }))
  if (spare > 0) { const use = button(spare > 1 ? `Use ${spare} from stock` : 'Use stock', () => mark([item.id], 'stock', use)); acts.append(use) }
  if (!item.found) acts.append(button('Link a model', () => editModel({ sku: item.key, product: item.title, variant: variantOnly(item) }, showQueue)))
  if (item.found && machine.slots) {
    const print = labelled('print', 'Print', () => item.plates > 1 ? choose(print) : printerDialog([item]))
    print.setAttribute('aria-label', `Print now: ${what}`)
    print.disabled = machine.busy
    print.title = machine.busy ? 'The printer is busy' : 'Print now on the printer'
    acts.append(print)
  }
  if (item.found) quick('open', 'Open in Bambu Studio', 'Open', el => open([item.id], el))
  if (item.found && item.pieces > 1) quick('parts', 'Print only some plates or parts', 'Parts', choose)
  quick('tick', 'Mark as printed', 'Printed', el => mark([item.id], 'printed', el))
  quick('cross', 'It failed', 'Failed', () => failDialog(`${item.title} failed`, item.left, (reason, many) => call('/api/mark', { ids: [item.id], event: 'failed', copies: { [item.id]: many }, reason })))
  if (manual(item)) quick('bin', 'Remove', 'Remove', el => run(el, async () => { await call('/api/remove', { id: item.id }); await showQueue() }))
  return h('li', { className: `job pick ${on ? 'on' : ''}`, onclick: e => { if (!e.target.closest('button, a, input')) pick(item) } },
    h('input', { type: 'checkbox', checked: on, 'aria-label': `Tick ${what}`, onchange: () => pick(item) }), peek(item),
    h('div', { className: 'wrap' },
      h('div', { className: 'title' }, item.title.split(/(?<=\/)/).flatMap(part => [part, h('wbr')])),
      h('div', {}, dot(item.hex), ` ${item.variant}`, shade(item)),
      h('div', { className: 'soft' }, [item.order_name, age(item), channel(item.channel), item.late === 'late' && `was due ${weekday(item.due)}`].filter((x, i, all) => x && all.indexOf(x) === i).join(' · ')),
      item.note && queue.find(i => i.left && i.order_id === item.order_id) === item && h('div', { className: 'note' }, `Customer note: ${item.note}`),
      item.more > 0 && h('div', { className: 'soft bad' }, 'This order has more than 30 lines. Check the rest in Shopify.'),
      item.plates > 1 && h('div', { className: 'soft warn' }, `${item.plates} plates: choose what to print first`),
      !item.found && h('div', { className: 'soft bad' }, item.check || (item.file ? `Cannot find ${item.file}` : 'No model linked'))),
    h('div', { className: 'right' },
      h('div', { className: 'big' }, `×${item.left}`),
      item.minutes && h('div', { className: 'soft' }, duration(item.minutes * item.left), h('br'), weight(item.grams * item.left)),
      made > 0 && h('div', { className: 'soft good' }, `${made} of ${item.quantity} ready`),
      spare > 0 && h('div', { className: 'soft good' }, `${item.stock} in stock`),
      failed > 0 && h('div', { className: 'soft bad' }, `Failed ${failed === 1 ? 'once' : `${failed} times`}`)), acts)
}

/** An order with printed items that still has to be sent. */
function readyCard(lines) {
  const first = lines[0], order = queue.filter(i => i.order_id === first.order_id && (!manual(i) || i.origin)), rest = sum(order, i => i.left)
  return h('li', { className: 'card ready' },
    h('div', { className: 'head' }, h('span', { className: 'title' }, first.order_name), h('span', { className: `pill ${rest ? '' : 'good'}` }, rest ? `${rest} more to print` : 'Ready to pack'),
      first.due && h('span', { className: `soft end ${{ late: 'bad', today: 'warn' }[first.late] || ''}` }, `${{ late: 'Late: was due', today: 'Send today,' }[first.late] || 'Send by'} ${weekday(first.due)}`)),
    lines.map(item => {
      const undo = h('button', { type: 'button', className: 'icon', title: 'Not printed: put it back in the queue', 'aria-label': `Not printed: ${item.title}, ${item.variant}, ${item.order_name}`, onclick: () => mark([item.id], 'undo', undo) }, icon('undo'))
      return h('div', { className: 'mini' }, peek(item), h('div', { className: 'wrap' }, h('div', {}, item.to_send > 1 && h('strong', {}, `${item.to_send} × `), item.title), h('div', { className: 'soft' }, dot(item.hex), ` ${item.variant}`, shade(item), count(item, 'stock') > 0 && ' · from stock')), undo)
    }),
    first.note && h('p', { className: 'note' }, `Customer note: ${first.note}`),
    !rest && h('div', { className: 'bar' }, h('a', { className: 'button main', href: `https://admin.shopify.com/store/${store}/orders/${first.order_id}`, target: '_blank', rel: 'noopener', title: 'Opens the order in Shopify' }, 'Buy label'),
      sending && button('Mark as sent', () => sentDialog(lines))))
}

/** The heading that a print goes under. The server sorts the queue by the day to send. */
function deadline(item) {
  if (!item.due) return 'No deadline'
  const tomorrow = new Date(Date.now() + 864e5).toDateString() === new Date(`${item.due}T12:00`).toDateString()
  return { late: 'Late', today: 'Send today' }[item.late] || (tomorrow ? 'Send tomorrow' : `Send by ${weekday(item.due)}`)
}

const variantOnly = item => item.variant.split(' / ').filter(part => ![item.colour, item.colour.split(' ').pop()].includes(part.toLowerCase())).join(', ')
/** The filament, if the customer only sees a simpler name for it: 'Blue' can be sky blue. */
const shade = item => item.colour?.includes(' ') && !item.variant.toLowerCase().includes(item.colour) ? h('strong', {}, ` in ${item.colour}`) : ''
const tickedItems = () => queue.filter(item => ticked.has(item.id))

function drawQueue() {
  const todo = queue.filter(item => item.left), done = queue.filter(item => !item.left), chosen = tickedItems()
  const copies = sum(todo, i => i.left), unknown = sum(todo.filter(i => !i.minutes), i => i.left)
  document.title = copies ? `(${copies}) Print queue` : 'Print queue'
  const groups = Map.groupBy(todo.filter(i => i.found && i.hex), i => i.colour)
  const ready = sum([...Map.groupBy(todo.filter(i => i.stock), i => `${i.key}|${i.colour}`).values()], items => Math.min(items[0].stock, sum(items, i => i.left)))
  const needs = [...groups].filter(([colour, items]) => colour in filament && sum(items, i => i.left * i.grams) > filament[colour])
  const one = chosen.length === 1 || chosen.every(i => i.found && i.hex && i.colour === chosen[0].colour)
  const several = chosen.some(i => i.plates > 1)
  const main = button('Open in Bambu Studio', () => open(chosen.map(i => i.id), main))
  main.disabled = !one || !chosen[0]?.found
  const direct = button(`Print ${sum(chosen, i => i.left)} now`, () => printerDialog(chosen), 'main')
  direct.disabled = main.disabled || several || !machine.slots || machine.busy
  const own = chosen.filter(manual), orders = chosen.length - own.length
  const remove = button(`Remove ${own.length}`, () => confirm(`Remove ${plural(own.length, 'item')} from the queue?${orders ? ' The ticked shop orders stay.' : ''}`) && run(remove, async () => {
    try { for (const { id } of own) await call('/api/remove', { id }) } finally { await showQueue() }
  }))
  const every = todo.every(i => ticked.has(i.id)), printed = button('Mark printed', () => mark(chosen.map(i => i.id), 'printed', printed))
  const tickAll = (items, all) => { ticked.clear(); if (!all) items.forEach(i => ticked.add(i.id)); drawQueue() }
  const why = [!one && 'Only prints of one colour can go together.', one && machine.busy && 'The printer is busy.', one && several && 'Choose the parts first of files with several plates.', own.length > 0 && orders > 0 && 'Shop orders cannot be removed.'].filter(Boolean).join(' ')
  const packs = [...Map.groupBy(done, i => i.order_id).values()]
  badge('queue', copies || '')
  const waiting = h('section', { hidden: !done.length }, h('h2', {}, `Waiting to be sent (${packs.length})`), h('ul', {}, packs.map(readyCard)))
  draw(h('div', { className: 'dash' },
    h('section', {}, ...(todo.length ? [
      h('div', { className: 'bar' }, h('div', { className: 'grow' }, h('strong', { className: 'big' }, plural(copies, 'print')), h('span', { className: 'soft' }, ` about ${duration(sum(todo, i => i.left * i.minutes))}, ${weight(sum(todo, i => i.left * i.grams))}${unknown ? ` (${unknown} without an estimate)` : ''}`)),
        done.length > 0 && button(`${packs.length} to send`, () => waiting.scrollIntoView({ block: 'start', behavior: 'smooth' }), 'jump')),
      h('div', { className: 'bar', role: 'group', 'aria-label': 'Tick prints' }, h('button', { type: 'button', className: 'chip', 'aria-pressed': every, onclick: () => tickAll(todo, every) }, 'Tick all'),
        [...groups].map(([colour, items]) => {
          const all = items.every(i => ticked.has(i.id))
          return h('button', { type: 'button', className: 'chip', 'aria-pressed': all, title: `Tick every ${colour} print`, onclick: () => tickAll(items, all) }, dot(items[0].hex), `${capital(colour)} ${sum(items, i => i.left)}`)
        })),
      ready > 0 && h('p', { className: 'good' }, `${ready} of these ${ready === 1 ? 'is' : 'are'} already printed and in stock.`),
      ...needs.map(([colour, items]) => h('p', { className: 'warn' }, `${capital(colour)} may run out: about ${weight(Math.max(0, filament[colour]))} left, and these prints need ${weight(sum(items, i => i.left * i.grams))}.`)),
      ...[...Map.groupBy(todo, deadline)].flatMap(([name, items]) => [h('h2', { className: `when ${{ Late: 'bad', 'Send today': 'warn' }[name] || ''}` }, name, h('span', { className: 'soft' }, plural(sum(items, i => i.left), 'print'))), h('ul', {}, items.map(jobRow))]),
      chosen.length > 0 && h('div', { className: 'bar chosen', role: 'group', 'aria-label': 'Ticked prints' },
        h('div', { className: 'grow' }, h('strong', {}, `${sum(chosen, i => i.left)} ticked`), h('div', { className: 'soft' }, why || `about ${duration(sum(chosen, i => i.left * i.minutes))}, ${weight(sum(chosen, i => i.left * i.grams))}`)),
        direct, main, printed, own.length > 0 && remove, h('button', { type: 'button', className: 'icon', title: 'Untick all', 'aria-label': 'Untick all', onclick: () => { ticked.clear(); drawQueue() } }, icon('cross')))
    ] : [h('p', { className: 'empty' }, 'Nothing to print. To reprint something, go to Orders. To print for stock, go to Models.')]).filter(Boolean)),
    h('div', { className: 'aside' }, strip, waiting)))
}

async function showQueue() {
  const data = await call('/api/queue')
  if (currentPage() !== 'queue') return
  queue = data.items
  filament = data.filament;
  ({ sending, store } = data)
  if (!machine.asked) await watch()
  for (const id of [...ticked]) if (!queue.some(i => i.id === id && i.left)) ticked.delete(id)
  if (data.problem) say(data.problem, true)
  drawQueue()
}

// Printing again, or for stock
const colourOptions = none => [...Object.keys(colours).map(name => h('option', { value: name }, capital(name))), h('option', { value: '' }, none)]
function printDialog(item, body, el) {
  if (item.found && (item.pieces > 1 || item.one_off)) return run(el, () => partsDialog(item, body))
  const copies = h('input', { type: 'number', min: 1, max: 50, value: 1 })
  const colour = body.sku && !item.fixed && h('select', {}, colourOptions('As saved in the file'))
  if (colour && item.colour) colour.value = item.colour
  const profile = h('p', { className: 'soft', role: 'status' })
  if (item.found) {
    call('/api/parts', body.from ? { item: body.from } : { sku: body.sku }).then(found => {
      const draw = () => { profile.textContent = `Profile: ${(colour ? colour.value : item.colour) ? found.profile : found.own_profile}` }
      if (colour) colour.onchange = draw
      draw()
    }).catch(() => {})  // it can be added without this
  }
  const add = async () => (await call('/api/add', { ...body, copies: Number(copies.value), colour: colour ? colour.value : '' })).id
  const later = button('Add to queue', () => run(later, async () => { await add(); dialog.close(); say(`Added to the queue.${body.sku ? ' Once you mark it Printed, it counts as stock.' : ''}`) }), 'main')
  const now = button('Open now', async () => { const id = await run(now, add); if (id) { dialog.close(); open([id]) } })
  show(`Print ${item.label || item.title}`, [colour && h('label', {}, 'Colour', colour), h('label', {}, 'Copies', copies), profile].filter(Boolean), [later, now])
}

/** Choose which plates and parts of a file to print. Each plate becomes a line in the queue, with its own colour. */
async function partsDialog(item, body) {
  const { plates, printer, profile, own_profile } = await call('/api/parts', body.from ? { item: body.from } : { sku: body.sku }), names = Object.keys(colours)
  const copies = h('input', { type: 'number', min: 1, max: body.replace ? item.left : 50, value: body.replace ? item.left : 1 }), hint = h('p', { className: 'soft', role: 'status' })
  const groups = plates.map(plate => {
    const on = new Set(plates.length > 1 && !body.replace ? [] : plate.objects.map(one => one.id)), box = h('section', { className: 'card' })
    const chosen = () => plate.objects.filter(one => on.has(one.id)), fixed = () => new Set(chosen().flatMap(one => one.slots)).size > 1 || chosen().some(one => one.painted)
    const colour = h('select', { 'aria-label': `Colour of ${plate.name}` }, names.map(name => h('option', { value: name }, capital(name))), !printer && h('option', { value: '' }, 'As saved in the file'))
    colour.value = item.colour || plate.objects[0].colour || names[0]
    colour.onchange = () => update()
    const note = h('p', { className: 'soft', style: 'margin:0' })
    const all = h('input', { type: 'checkbox', onchange: () => { plate.objects.forEach(one => on[all.checked ? 'add' : 'delete'](one.id)); update() } })
    const parts = plate.objects.map(one => ({ one, tick: h('input', { type: 'checkbox', onchange: () => { on[on.has(one.id) ? 'delete' : 'add'](one.id); update() } }) }))
    const draw = () => {
      all.checked = on.size === plate.objects.length
      all.indeterminate = on.size > 0 && !all.checked
      parts.forEach(({ one, tick }) => { tick.checked = on.has(one.id) })
      box.classList.toggle('on', on.size > 0)
      colour.hidden = !on.size || fixed()
      const own = fixed() || !colour.value
      note.textContent = !on.size ? '' : own && printer ? `More than one colour, so it prints as saved. It is set up for ${printer}: open it in Bambu Studio and change the printer first.`
        : `${fixed() ? 'More than one colour, so it prints in its own colours. ' : ''}Profile: ${own ? own_profile : profile}`
    }
    box.append(picture({ ...item, hex: '', pick: null, plate: plate.number }, 320), h('label', { className: 'tickline title' }, all, plate.name),
      ...(parts.length > 1 ? parts.map(({ one, tick }) => h('label', { className: 'tickline part' }, tick, h('span', { className: 'wrap' }, one.hexes.map(hex => [dot(hex.slice(0, 7)), ' ']).flat(), one.name))) : [h('p', { className: 'soft wrap' }, plate.objects[0].name)]), colour, note)
    return { box, draw, pick: () => on.size > 0 && { plate: plate.number, objects: [...on], colour: fixed() ? '' : colour.value } }
  })
  const picks = () => groups.map(group => group.pick()).filter(Boolean)
  const later = button(body.replace ? 'Print only these' : 'Add to queue', () => run(later, async () => {
    const { ids } = await call('/api/add', { ...body, picks: picks(), copies: Number(copies.value) })
    ticked.delete(body.from)
    dialog.close()
    say(`${plural(ids.length, 'print')} added to the queue.`)
    if (currentPage() === 'queue' || currentPage() === 'models') await pages[currentPage()]()
  }), 'main')
  const update = () => {
    groups.forEach(group => group.draw())
    const many = picks().length
    later.disabled = !many
    hint.textContent = !many ? 'Tick what you want to print.' : body.replace ? 'These take the place of the whole print in the queue. What you leave out counts as done.' : many > 1 ? `This adds ${many} prints, one for each plate.` : ''
  }
  update()
  show(`Print ${item.label || item.title}`, [h('div', { className: 'plates' }, groups.map(group => group.box)), h('label', {}, 'Copies', copies), hint], [later], plates.length > 1)
}

// Orders
async function showOrders() {
  const { items, store } = await call('/api/orders')
  if (currentPage() !== 'orders') return
  const search = h('input', { type: 'search', className: 'grow', placeholder: 'Search by order, product, SKU or colour', 'aria-label': 'Search orders' })
  const list = h('ul'), more = button('Show more', () => { limit += 40; draw() })
  let limit = 40, kind = 'all'
  const orders = [...Map.groupBy(items.reverse(), i => i.order_id && !manual(i) ? i.order_id : i.id).values()]
  const kinds = [['all', 'All', () => true], ['open', 'To send', lines => orderState(lines) === 'To send'], ['sent', 'Sent', lines => orderState(lines) === 'Sent'], ['own', 'Reprints, stock and one-offs', lines => manual(lines[0])]]
  const filters = h('div', { className: 'bar', role: 'group', 'aria-label': 'Show' })
  function draw() {
    const words = search.value.toLowerCase().split(/\s+/).filter(Boolean)
    filters.replaceChildren(...kinds.map(([key, text, fits]) => h('button', { type: 'button', className: 'chip', 'aria-pressed': key === kind, onclick: () => { kind = key; limit = 40; draw() } }, `${text} ${orders.filter(fits).length}`)))
    const found = orders.filter(kinds.find(([key]) => key === kind)[2]).map(whole => [whole.filter(i => { const text = [i.order_name, i.title, i.variant, i.sku, channel(i.channel)].join(' ').toLowerCase(); return words.every(w => text.includes(w)) }), whole]).filter(([lines]) => lines.length)
    list.replaceChildren(...found.slice(0, limit).map(([lines, whole]) => orderCard(lines, store, whole)))
    if (!found.length) list.append(h('li', { className: 'empty' }, 'No orders match.'))
    more.hidden = found.length <= limit
  }
  search.oninput = () => { limit = 40; draw() }
  draw()
  page.replaceChildren(h('div', { className: 'bar' }, search), filters, list, h('div', { className: 'bar', style: 'margin-top:14px' }, more),
    h('p', { className: 'soft' }, 'Shopify only gives the last 60 days. The app keeps every order it has seen, so this list grows from now on.'))
}

function orderState(lines) {
  if (manual(lines[0])) return lines[0].left ? 'In the queue' : 'Printed'
  return lines.every(i => !i.quantity) ? 'Cancelled' : lines.some(i => i.to_send) ? 'To send' : 'Sent'
}

function orderCard(lines, store, whole) {
  const first = lines[0], state = orderState(whole), sale = !manual(first) && state !== 'Cancelled', left = sale && costsKnown() && total(orderParts(whole))
  return h('li', { className: 'card' },
    h('div', { className: 'head' },
      first.order_id ? h('a', { className: 'title', href: `https://admin.shopify.com/store/${store}/orders/${first.order_id}`, target: '_blank', rel: 'noopener', title: 'Open in Shopify' }, first.order_name) : h('span', { className: 'title' }, first.order_name),
      h('span', { className: `pill ${['To send', 'In the queue'].includes(state) ? 'good' : ''}` }, state),
      h('span', { className: 'soft' }, [day(first.date), !manual(first) && channel(first.channel)].filter(Boolean).join(' · ')),
      sale && h('span', { className: 'soft end' }, money(income(whole), first.currency), first.postage > 0 && ` + ${money(first.postage, first.currency)} postage`),
      sale && costsKnown() && h('button', { type: 'button', className: `profit ${left < 0 ? 'bad' : ''}`, title: 'Show how this was worked out', onclick: () => profitDialog(whole) }, `About ${money(left, first.currency)} profit`)),
    lines.map(item => {
      const failed = sum(item.events.filter(e => e.event === 'failed'), e => e.copies)
      return h('div', { className: 'line shots' }, h('div', { className: 'pair' }, peek(item), item.photos.slice(-1).map(photo)),
        h('div', { className: 'wrap' }, h('div', {}, item.title), h('div', { className: 'soft' }, dot(item.hex), ` ${item.variant || item.sku}`, shade(item), failed > 0 && h('span', { className: 'bad' }, ` · ${failed} failed`))),
        h('div', { className: 'big' }, `×${item.quantity}`),
        h('button', { type: 'button', disabled: !item.found, title: item.found ? '' : 'No model is linked to this SKU', onclick: e => printDialog(item, { from: item.id }, e.target) }, 'Print again'))
    }))
}

// Models, with a tab for each first folder in the models folder
let folder = 'All'
const ONE_OFFS = 'One-offs', folderOf = m => !m.file ? 'No file' : !m.file.includes('/') ? 'Not in a folder' : m.file.startsWith('models/') ? 'App folder' : m.file.split('/')[0]
async function showModels() {
  const [data, { items }] = await Promise.all([call('/api/models'), call('/api/orders')])
  if (currentPage() !== 'models') return
  const search = h('input', { type: 'search', className: 'grow', placeholder: 'Search by SKU, product or file', 'aria-label': 'Search models' })
  const filter = h('select', { 'aria-label': 'Filter' }, [['all', 'All models'], ['none', 'Without a file'], ['note', 'With a note'], ['time', 'Without an estimate']].map(([value, text]) => h('option', { value }, text)))
  const list = h('ul'), count = h('p', { className: 'soft' }), tabs = h('div', { className: 'bar tabs', role: 'group', 'aria-label': 'Folders' })
  const folders = Map.groupBy(data.models, folderOf), sales = Map.groupBy(items, i => i.key), last = ['App folder', 'Not in a folder', 'No file']
  folders.set(ONE_OFFS, (folders.get(ONE_OFFS) || []).reverse())  // the newest first
  const names = ['All', ONE_OFFS, ...[...folders.keys()].filter(name => name !== ONE_OFFS && !last.includes(name)).sort(), ...last.filter(name => folders.has(name))]
  if (!names.includes(folder)) folder = 'All'
  tabs.replaceChildren(...names.map(name => h('button', { type: 'button', className: 'chip', 'aria-pressed': name === folder, onclick: e => {
    folder = name
    for (const tab of tabs.children) tab.setAttribute('aria-pressed', tab === e.currentTarget)
    draw()
  } }, `${name} ${(folders.get(name) || data.models).length}`)))
  function card(m) {
    const lines = sales.get(m.sku) || [], left = sum(lines, i => i.left), made = lines.flatMap(i => i.events.filter(e => e.event === 'printed'))
    return h('li', { className: 'card' }, h('div', { className: 'line' }, peek(m),
      h('div', { className: 'wrap' }, h('div', { className: 'title' }, m.label || m.sku), h('div', { className: 'soft' }, m.sku),
        h('div', { className: `soft ${m.found ? '' : 'bad'}` }, m.found ? m.file : m.file ? `Cannot find ${m.file}` : 'No file'),
        m.found && h('div', { className: 'soft' }, [m.plates > 1 && plural(m.plates, 'plate'), plural(m.pieces, 'part'), made.length ? `printed ${plural(sum(made, e => e.copies), 'time')}, last on ${day(made.map(e => e.date).sort().at(-1))}` : 'not printed yet'].filter(Boolean).join(' · ')),
        m.shade && h('div', { className: 'soft' }, dot(colours[m.shade]), ` Sold as ${m.shade.split(' ').pop()}, printed in ${m.shade}`), m.check && h('div', { className: 'soft' }, `Note: ${m.check}`),
        left > 0 && h('a', { className: 'pill good', href: '#queue' }, `${left} in the queue`)),
      h('div', { className: 'soft right' }, m.minutes ? [h('div', {}, duration(m.minutes)), h('div', {}, weight(m.grams))] : m.found ? m.estimated ? 'no estimate' : 'estimate follows' : ''),
      h('div', { className: 'bar' }, h('button', { type: 'button', disabled: !m.found, onclick: e => printDialog(m, { sku: m.sku }, e.target) }, 'Print'),
        button('Edit', () => editModel(m, showModels, data.files), 'quiet'))))
  }
  function draw() {
    const words = search.value.toLowerCase().split(/\s+/).filter(Boolean)
    const found = (folders.get(folder) || data.models).filter(m => words.every(w => [m.sku, m.product, m.variant, m.file, m.check].join(' ').toLowerCase().includes(w)) &&
      { all: true, none: !m.found, note: m.check, time: m.found && !m.minutes }[filter.value])
    count.textContent = folder === ONE_OFFS ? 'Send a 3MF file to the bot in Discord with /print, and it appears here. The files are in the One-offs folder of your models.'
      : `${plural(found.length, 'model')}. The list is saved in models.csv, which you can still edit in Excel.`
    list.replaceChildren(...found.map(card))
    if (!found.length) list.append(h('li', { className: 'empty' }, 'No models match.'))
  }
  search.oninput = filter.onchange = draw
  draw()
  const store = button('Check store', () => run(store, () => checkStore(data.files)))
  const rename = button('Rename files', () => run(rename, renameDialog))
  const undo = button(`Undo rename (${data.undo})`, () => run(undo, async () => {
    if (confirm(`Give ${plural(data.undo, 'file')} the old name and the old object names back?`)) report('put back', await call('/api/rename-undo', {}))
  }))
  page.replaceChildren(h('div', { className: 'bar' }, search, filter, button('Add model', () => editModel({}, showModels, data.files), 'main')), h('div', { className: 'bar' }, store, rename, data.undo > 0 && undo), tabs, count, list)
}

async function editModel(model, done, files) {
  files ||= (await call('/api/models')).files
  const isNew = !('found' in model)
  const field = (text, name, extra = {}) => { const el = h('input', { name, value: model[name] || '', ...extra }); return [h('label', {}, text, el), el] }
  const [skuLabel, sku] = field('SKU, without the colour', 'sku'), [productLabel, product] = field('Product name', 'product')
  const [variantLabel, variant] = field('Variant, without the colour', 'variant'), [checkLabel, check] = field('Note, for example: To be designed', 'check')
  const [fileLabel, file] = field('3MF file: type part of its name and pick it', 'file', { autocomplete: 'off' })
  file.setAttribute('list', 'files')
  // Colours such as 'sky blue' are shades of one that is sold as 'blue'
  const shades = Object.keys(colours).filter(name => name.includes(' ')), shadeOf = h('select', {}, h('option', { value: '' }, 'As sold'), shades.map(name => h('option', { value: name, selected: name === model.shade }, `${capital(name.split(' ').pop())} prints in ${name}`)))
  const look = h('div', { style: 'width:160px;margin-bottom:12px' }), problem = h('p', { className: 'bad', role: 'alert' })
  const drawLook = () => look.replaceChildren(files.includes(file.value) ? picture({ file: file.value, stamp: Date.now() }) : '')
  file.oninput = drawLook
  drawLook()
  const save = button('Save', async () => {
    save.disabled = true
    try {
      await call('/api/model', { old: isNew ? '' : model.sku, sku: sku.value, product: product.value, variant: variant.value, file: file.value, check: check.value, shade: shadeOf.value })
      dialog.close()
      say(`${sku.value} is saved.`)
      await done()
    } catch (e) { problem.textContent = e.message }
    save.disabled = false
  }, 'main')
  const remove = button('Delete', () => confirm(`Take ${model.sku} out of the list? The 3MF file stays.`) && run(remove, async () => { await call('/api/model-delete', { sku: model.sku }); dialog.close(); await done() }), 'quiet bad')
  show(isNew ? 'Add a model' : 'Edit model', [skuLabel, productLabel, variantLabel, fileLabel, look, shades.length > 0 && !model.fixed && h('label', {}, 'Filament', shadeOf), checkLabel, problem, h('datalist', { id: 'files' }, files.map(value => h('option', { value })))].filter(Boolean), [save, !isNew && remove])
}

async function checkStore(files) {
  say('Reading the store…')
  const { missing, gone, without_sku } = await call('/api/store', {})
  say('')
  const parts = []
  if (missing.length) parts.push(h('h3', {}, 'In the store, but not in the list'), missing.map(m => h('div', { className: 'line', style: 'grid-template-columns:1fr auto' }, h('div', {}, m.product, h('div', { className: 'soft' }, [m.sku, m.variant].filter(Boolean).join(' · '))), button('Add', () => editModel(m, showModels, files)))))
  if (without_sku.length) parts.push(h('h3', { style: 'margin-top:16px' }, 'Variants without a SKU: the app cannot match these when they sell'), without_sku.map(p => h('p', {}, `${p.product}: ${plural(p.variants, 'variant')} (${p.options.join('; ')})`)))
  if (gone.length) parts.push(h('h3', { style: 'margin-top:16px' }, 'In the list, but not in the store'), h('p', { className: 'wrap' }, gone.join(', ')))
  if (!parts.length) parts.push(h('p', {}, 'Every SKU in the store is in the list.'))
  show('Store check', parts.flat(), [])
  await showModels()
}

async function renameDialog() {
  say('Reading the files…')
  const { changes } = await call('/api/rename')
  say('')
  if (!changes.length) return show('Rename files', [h('p', {}, 'Every file and object already has its product name.')], [])
  const go = button(`Rename ${plural(changes.length, 'file')}`, () => run(go, async () => { go.textContent = 'Renaming…'; report('renamed', await call('/api/rename', {})) }), 'main')
  show('Rename files', [
    h('p', {}, 'Each file becomes “Product - Variant - SKU”, and the objects inside get the same name. Files stay in their folders. Each original is copied to the backup folder of this app first, and you can undo it.'),
    h('p', {}, 'Close these files in Bambu Studio before you start.'),
    h('div', { className: 'scroll' }, h('table', {}, h('thead', {}, h('tr', {}, ['Now', 'New name', 'Objects inside now'].map(text => h('th', {}, text)))),
      h('tbody', {}, changes.map(c => h('tr', {}, h('td', { className: 'wrap' }, c.old.split('/').pop()), h('td', { className: 'wrap' }, c.new.split('/').pop()), h('td', { className: 'wrap soft' }, c.objects.join(', ')))))))], [go], true)
}

function report(word, { renamed, problems }) {
  show('Rename files', [h('p', {}, `${plural(renamed, 'file')} ${word}.`), ...problems.map(text => h('p', { className: 'bad wrap' }, `Not changed: ${text}`))], [])
  return showModels()
}

// Statistics
let range = 30
function tooltip(el, value, text) {
  el.tabIndex = 0
  const place = (x, y) => { tip.replaceChildren(h('b', {}, value), text); tip.hidden = false; tip.style.left = `${Math.min(x + 14, innerWidth - tip.offsetWidth - 8)}px`; tip.style.top = `${Math.max(8, y - tip.offsetHeight - 10)}px` }
  el.onpointermove = e => place(e.clientX, e.clientY)
  el.onfocus = () => { const box = el.getBoundingClientRect(); place(box.left, box.top) }
  el.onpointerleave = el.onblur = () => { tip.hidden = true }
  return el
}

function bars(title, rows, format, none) {
  const top = Math.max(...rows.map(r => r.value))
  return h('section', { className: 'card' }, h('h3', {}, title), rows.length ? h('div', { className: 'rows' }, rows.map(r => tooltip(h('div', { className: 'row' },
    h('div', { className: 'wrap' }, r.hex !== undefined && [dot(r.hex), ' '], r.name), h('div', { className: 'track' }, h('div', { className: 'fill', style: `width:${Math.max(0, r.value / top * 100)}%` })), h('div', { className: 'number' }, format(r.value))),
    format(r.value), r.detail))) : h('p', { className: 'soft' }, none))
}

function weeks(items, from) {
  const monday = date => { const d = new Date(date); d.setHours(0, 0, 0, 0); d.setDate(d.getDate() - (d.getDay() + 6) % 7); return d }
  const list = [], last = monday(Date.now())
  for (let d = monday(from); d <= last; d.setDate(d.getDate() + 7)) list.push({ start: new Date(d), value: 0 })
  for (const i of items) { const week = list.find(w => +w.start === +monday(i.date)); if (week) week.value += i.quantity }
  const step = [1, 2, 5, 10, 20, 25, 50, 100, 200, 500, 1000].find(s => s * 4 >= Math.max(...list.map(w => w.value))) || 5000
  const top = step * Math.max(1, Math.ceil(Math.max(...list.map(w => w.value)) / step)), every = Math.ceil(list.length / 8)
  const name = w => w.start.toLocaleDateString('en-GB', { day: 'numeric', month: 'short' })
  return h('section', { className: 'card wideonly' }, h('h3', {}, 'Prints sold per week'),
    h('div', { className: 'plot' }, Array.from({ length: top / step }, (_, n) => h('div', { className: 'grid', style: `bottom:${(n + 1) * step / top * 100}%` }, h('span', {}, (n + 1) * step))),
      h('div', { className: 'columns' }, list.map((w, n) => tooltip(h('div', { className: 'column' }, w.value > 0 && h('i', { style: `height:${w.value / top * 100}%` }), n % every === 0 && h('span', {}, name(w))), plural(w.value, 'print'), `Week of ${name(w)}`)))),
    h('details', {}, h('summary', {}, 'Show as a table'), h('table', {}, h('tbody', {}, list.map(w => h('tr', {}, h('td', {}, `Week of ${day(w.start)}`), h('td', { className: 'number' }, w.value)))))))
}

async function showStats() {
  const data = await call('/api/orders')
  if (currentPage() === 'stats') drawStats(data)
}

function drawStats(data) {
  const first = Math.min(Date.now(), ...data.items.map(i => +new Date(i.date))), from = Math.max(first, range ? Date.now() - range * 864e5 : 0)
  const inside = date => +new Date(date) >= from
  const sold = data.items.filter(i => !manual(i) && i.quantity && inside(i.date) && (i.file || i.key))
  const made = data.items.flatMap(i => i.events.filter(e => inside(e.date)).map(e => ({ ...e, item: i })))
  const printed = made.filter(e => e.event === 'printed'), failed = made.filter(e => e.event === 'failed')
  const currency = data.items.find(i => i.currency)?.currency, cash = value => money(value, currency)
  const group = (key, make) => [...Map.groupBy(sold, key)].map(([name, items]) => make(name, items)).sort((a, b) => b.value - a.value)
  const name = i => i.label || i.title
  const best = group(name, (n, items) => ({ name: n, value: pieces(items), detail: `${n}: ${cash(income(items))}` })).slice(0, 10)
  const ahead = group(i => i.hex ? `${name(i)}|${i.colour}` : '', (n, items) => ({ name: name(items[0]), hex: items[0].hex, value: n && pieces(items), detail: `${name(items[0])}, ${items[0].colour}` })).filter(r => r.value > 1).slice(0, 10)
  const colour = group(i => i.colour, (n, items) => ({ name: n ? capital(n) : 'Fixed colours', hex: items[0].hex, value: pieces(items), detail: `${n ? capital(n) : 'Fixed colours'}: about ${weight(sum(items, i => i.quantity * i.grams))}` }))
  const hourly = [...Map.groupBy(sold.filter(i => i.minutes), name)].map(([n, items]) => ({ name: n, value: income(items) / (sum(items, i => i.quantity * i.minutes) / 60), detail: `${n}: ${cash(income(items) / pieces(items))} each, ${duration(items[0].minutes)}` })).sort((a, b) => b.value - a.value).slice(0, 10)
  // Profit: what is left of the price and postage after filament, power, printer, failed prints, packaging and shop fees
  const inOrder = Map.groupBy(data.items.filter(i => !manual(i) && i.quantity), i => i.order_id)
  const wasted = Map.groupBy(failed, e => name(e.item)), waste = n => sum(wasted.get(n) || [], e => e.copies * printCost(e.item))
  const left = (items, n) => sum(items, i => i.quantity * net(i, pieces(inOrder.get(i.order_id) || [i]))) - waste(n)
  const known = costsKnown()
  const profit = group(name, (n, items) => ({ name: n, value: left(items, n), detail: `${n}: ${cash(left(items, n) / pieces(items))} each of ${cash(income(items) / pieces(items))}, ${plural(pieces(items), 'print')} sold` })).slice(0, 15)
  const why = [...Map.groupBy(failed.filter(e => e.reason), e => e.reason)].map(([n, list]) => ({ name: n, value: sum(list, e => e.copies), detail: n })).sort((a, b) => b.value - a.value)
  const tile = (text, value, extra) => h('div', { className: 'card' }, h('div', { className: 'soft' }, text), h('div', { className: 'value' }, value), h('div', { className: 'soft' }, extra))
  const guessed = sum(printed.filter(e => !e.item.minutes), e => e.copies), note = guessed ? `estimated, without ${plural(guessed, 'print')}` : 'estimated'
  const copies = sum(printed, e => e.copies), broken = sum(failed, e => e.copies)
  draw(
    h('div', { className: 'bar' }, [[7, '7 days'], [30, '30 days'], [90, '90 days'], [365, '12 months'], [0, 'All']].map(([days, text]) => h('button', { type: 'button', className: 'chip', 'aria-pressed': range === days, onclick: () => { range = days; drawStats(data) } }, text)),
      h('span', { className: 'soft' }, `From ${day(from)}`)),
    h('div', { className: 'tiles few' },
      tile('Prints sold', pieces(sold), cash(income(sold))),
      tile('Profit', known ? cash(sum(profit.length ? [...Map.groupBy(sold, name)] : [], ([n, items]) => left(items, n))) : '–', known ? 'estimated, with the postage that customers paid' : button('Enter your costs', settingsDialog)),
      tile('Print time', duration(sum(printed, e => e.copies * e.item.minutes)), note),
      tile('Filament used', weight(sum(printed, e => e.copies * e.item.grams)), note),
      tile('Failed prints', broken, copies + broken ? `${(broken / (copies + broken) * 100).toFixed(1)}% of all prints` : 'nothing printed')),
    h('div', { className: 'charts' }, weeks(sold, from), bars('Best sellers', best, String, 'No sales in this period.'), known && bars('Profit per product', profit, cash, 'No sales in this period.'), bars('Earns most per hour of printing, before costs', hourly, cash, 'No sales in this period.'),
      bars('Sold by colour', colour, String, 'No sales in this period.'), bars('Worth printing ahead: sold more than once', ahead, String, 'Nothing sold twice in the same colour.'),
      why.length > 0 && bars('Why prints fail', why, String),
      failed.length > 0 && bars('Failed most often', [...Map.groupBy(failed, e => name(e.item))].map(([n, list]) => ({ name: n, value: sum(list, e => e.copies), detail: n })).sort((a, b) => b.value - a.value).slice(0, 10), String)))
}

// Stock: printed parts on the shelf
async function showStock() {
  const { items, models } = await call('/api/stock')
  if (currentPage() !== 'stock') return
  const name = m => `${m.label || m.sku} (${m.sku})`
  const model = h('input', { className: 'grow', placeholder: 'Type part of a model name and pick it', 'aria-label': 'Model' })
  model.setAttribute('list', 'models')
  const colour = h('select', { 'aria-label': 'Colour' }, colourOptions('Fixed colours'))
  const copies = h('input', { type: 'number', min: 1, max: 1000, value: 1, style: 'width:80px', 'aria-label': 'Number of parts' })
  model.oninput = () => {
    colour.disabled = !!models.find(m => name(m) === model.value)?.fixed
    if (colour.disabled) colour.value = ''
  }
  const change = async (part, add, el) => {
    await run(el, () => call('/api/stock', { sku: part.sku, colour: part.colour, add }))
    await run(null, showStock)
  }
  const add = button('Add to stock', () => {
    const chosen = models.find(m => name(m) === model.value)
    if (!chosen) return say('Pick a model from the list first.', true)
    say(`${chosen.label || chosen.sku}: ${copies.value} added.`)
    change({ sku: chosen.sku, colour: colour.value }, Number(copies.value), add)
  }, 'main')
  items.sort((a, b) => (a.label || a.sku).localeCompare(b.label || b.sku) || a.colour.localeCompare(b.colour))
  draw(
    h('div', { className: 'bar' }, model, h('datalist', { id: 'models' }, models.map(m => h('option', { value: name(m) }))), colour, copies, add),
    h('p', { className: 'soft' }, items.length ? `${plural(sum(items, i => i.copies), 'part')} on the shelf. ` : '',
      'When an order needs one of these, the queue tells you. Stock prints from the Models page are added here once you mark them Printed.'),
    items.length ? h('ul', {}, items.map(i => {
      const what = `${i.label || i.sku}, ${i.colour || 'fixed colours'}`
      const count = h('input', { type: 'number', min: 0, max: 1000, value: i.copies, style: 'width:74px', 'aria-label': `Parts of ${what}`, onchange: () => change(i, Number(count.value) - i.copies, count) })
      const step = (text, by, label) => { const el = h('button', { type: 'button', 'aria-label': `${label}: ${what}`, onclick: () => change(i, by, el) }, text); return el }
      return h('li', { className: 'card' }, h('div', { className: 'line' }, peek(i),
        h('div', { className: 'wrap' }, h('div', { className: 'title' }, i.label || i.sku), h('div', { className: 'soft' }, dot(i.hex), ` ${capital(i.colour) || 'Fixed colours'} · ${i.sku}`)),
        h('div', { className: 'count' }, step('−', -1, 'One less'), count, step('+', 1, 'One more')),
        h('button', { type: 'button', disabled: !i.found, onclick: e => printDialog(i, { sku: i.sku }, e.target) }, 'Print more')))
    })) : h('p', { className: 'empty' }, 'Nothing on the shelf yet.'))
}

// Filament
async function showFilament() {
  const [{ rolls, kinds, problem }, { items }] = await Promise.all([call('/api/filament'), call('/api/orders')])
  if (currentPage() !== 'filament') return
  const month = Date.now() - 30 * 864e5
  const send = (body, el) => run(el, async () => { await call('/api/filament', body); await showFilament() })
  const full = roll => [roll.kind, roll.name].filter(Boolean).join(' ')
  const rollRow = roll => {
    const what = `${full(roll)}, ${roll.colour}`
    const state = roll.ready ? `Loaded, slot ${roll.place}` : roll.place ? `Slot ${roll.place}, not loaded` : roll.id.startsWith('spare-') ? 'Spare' : 'On the shelf'
    const grams = h('input', { type: 'number', min: 0, max: 10000, value: Math.round(roll.grams), 'aria-label': `Grams left on ${what}`, onchange: () => send({ id: roll.id, grams: grams.value }, grams) })
    const bin = h('button', { type: 'button', className: 'icon bin', title: 'Remove this roll', 'aria-label': `Remove ${what}`, onclick: () => confirm(`Remove this roll of ${full(roll)} (${weight(roll.grams)})?`) && send({ id: roll.id, remove: true }, bin) }, icon('bin'))
    return h('li', { className: 'roll' },
      h('div', { className: 'head' }, h('div', { className: 'wrap grow' }, h('strong', {}, roll.kind), roll.name && h('div', { className: 'soft' }, roll.name)), h('span', { className: `pill ${roll.ready ? 'good' : ''}` }, state)),
      roll.grams === null ? h('div', { className: 'soft' }, 'No Bambu Lab tag, so the printer cannot weigh it.') : [
        h('div', { className: 'progress' }, h('div', { className: roll.grams < 100 ? 'low' : '', style: `width:${Math.min(100, roll.grams / roll.weight * 100)}%` })),
        roll.place ? h('div', { className: 'soft' }, `${weight(roll.grams)} left of ${weight(roll.weight)}`)
          : h('div', { className: 'edit soft' }, grams, `g left of ${weight(roll.weight)}`, !roll.id.startsWith('spare-') && h('span', { className: 'wrap' }, `last in the printer ${weekday(roll.date)}`), bin)])
  }
  const names = [...new Set([...rolls.map(r => r.colour), ...Object.keys(colours)])].filter(Boolean)
  if (rolls.some(r => !r.colour)) names.push('')
  const card = name => {
    const own = rolls.filter(r => r.colour === name).sort((a, b) => b.ready - a.ready || !!b.place - !!a.place || a.grams - b.grams), sold = items.filter(i => name && i.colour === name)
    const known = own.every(r => r.grams !== null), all = sum(own, r => r.grams), loaded = own.filter(r => r.ready), inside = sum(loaded, r => r.grams), need = sum(sold, i => i.left * i.grams)
    const used = sum(sold, i => i.grams * sum(i.events.filter(e => e.event === 'printed' && new Date(e.date) > month), e => e.copies))
    const [text, tone] = !need ? ['Not needed by the queue', ''] : !own.length ? [`No roll known. The queue needs ${weight(need)}`, 'bad'] : known && need > all ? [`Not enough: the queue needs ${weight(need)}`, 'bad']
      : !loaded.length ? [`Not loaded. The queue needs ${weight(need)}`, 'warn'] : known && need > inside ? [`The loaded roll will run out: the queue needs ${weight(need)}`, 'warn'] : [`The queue needs ${weight(need)}`, '']
    const same = [...Map.groupBy(own.filter(r => r.name), r => `${r.kind}|${r.hex}`).values()].map(([r]) => {
      const el = button(`+1 kg ${full(r)}`, () => send({ kind: r.kind, hex: r.hex, grams: 1000 }, el))
      return el
    })
    return h('section', { className: 'card' },
      h('div', { className: 'spool' }, h('span', { className: 'dot', style: `--fill:${own[0]?.hex || colours[name] || 'transparent'}` }), h('div', {}, h('div', { className: 'soft' }, name ? capital(name) : 'Not one of your colours'),
        h('div', { className: 'value' }, own.length && known ? weight(all) : '–'), own.length > 1 && h('div', { className: 'soft' }, `on ${own.length} rolls`))),
      h('div', { className: `soft ${tone}`, style: 'margin-top:10px' }, text), h('div', { className: 'soft' }, `${weight(used)} used in 30 days`),
      h('ul', {}, own.map(rollRow)), h('div', { className: 'bar', style: 'margin:12px 0 0' }, same.length ? same : button('Add a roll', () => rollDialog(kinds, colours[name]))))
  }
  const inside = rolls.filter(r => r.place), shelf = rolls.filter(r => !r.place)
  draw(
    h('div', { className: 'bar' }, h('div', { className: 'grow' }, h('strong', { className: 'big' }, `${plural(inside.length, 'roll')} in the printer`), h('span', { className: 'soft' }, ` ${weight(sum(inside, r => r.grams))} · ${shelf.length} on the shelf, ${weight(sum(shelf, r => r.grams))}`)),
      button('Add a roll', () => rollDialog(kinds), 'main')),
    problem && h('p', { className: 'bad' }, `${problem} So what is loaded may be out of date.`),
    h('p', { className: 'soft' }, 'The printer weighs Bambu Lab rolls itself, and a roll you take out stays here with what was left on it. Add your unopened rolls yourself. Once you put one in the printer, it is no longer counted as a spare.'),
    h('div', { className: 'tiles rolls' }, names.map(card)))
}

function rollDialog(kinds, near) {
  const kind = h('select', {}, Object.keys(kinds).map(name => h('option', { value: name }, name))), hex = h('select'), look = h('span', { className: 'dot' })
  const grams = h('input', { type: 'number', min: 1, max: 10000, value: 1000 }), copies = h('input', { type: 'number', min: 1, max: 50, value: 1 })
  const rgb = value => [1, 3, 5].map(i => parseInt(value.slice(i, i + 2), 16)), distance = (a, b) => sum(rgb(a).map((x, i) => (x - rgb(b)[i]) ** 2), x => x)
  const paint = () => { look.style.background = hex.value }
  const list = () => {
    const values = Object.keys(kinds[kind.value])
    hex.replaceChildren(...values.map(value => h('option', { value }, kinds[kind.value][value])))
    if (near) hex.value = values.reduce((best, value) => distance(value, near) < distance(best, near) ? value : best)
    paint()
  }
  kind.value = 'PLA Matte' in kinds ? 'PLA Matte' : Object.keys(kinds)[0]
  kind.onchange = list
  hex.onchange = paint
  list()
  const add = button('Add', () => run(add, async () => { await call('/api/filament', { kind: kind.value, hex: hex.value, grams: grams.value, copies: copies.value }); dialog.close(); await showFilament() }), 'main')
  show('Add a roll', [h('label', {}, 'Kind', kind), h('label', {}, 'Colour', h('span', { className: 'spool' }, look, hex)), h('div', { className: 'fields' }, h('label', {}, 'Grams on each roll', grams), h('label', {}, 'Number of rolls', copies))], [add])
}

// Settings
const SETTINGS = [['Sending', [['handling_days', 'Working days to send an order, when Shopify gives no date']]],
  ['Your day, for the advice on what to print when', [['day_start', 'Starts at (hour, 0 to 24)'], ['day_end', 'Ends at (hour, 0 to 24)']]],
  ['Costs, for the profit', [['filament_kg', 'Filament, per kg'], ['power_watts', 'Average power of the printer, in watts'], ['power_kwh', 'Electricity, per kWh'], ['printer_hour', 'Wear of the printer, per hour of printing'],
    ['packaging', 'Packaging material, per order (labels are read from Shopify)'], ['fee_web', 'Online store: fees in % of price and postage'], ['fee_web_fixed', 'Online store: fixed fee per order'], ['fee_ebay', 'eBay: fees in % of price and postage'], ['fee_ebay_fixed', 'eBay: fixed fee per order']]]]
function settingsDialog() {
  const fields = {}
  const save = button('Save', () => run(save, async () => {
    await call('/api/settings', Object.fromEntries(Object.entries(fields).map(([key, el]) => [key, el.value])))
    ;({ costs } = await call('/api/settings'))
    dialog.close()
    say('Saved.')
    await load()
  }), 'main')
  show('Settings', SETTINGS.flatMap(([title, list]) => [h('h3', { style: 'margin-top:16px' }, title), h('div', { className: 'fields' }, list.map(([key, text]) => h('label', {}, text, fields[key] = h('input', { type: 'number', min: 0, step: 'any', value: costs[key] }))))]), [save])
}
$('settings').onclick = settingsDialog
$('more').onclick = () => show('More', [h('div', { className: 'menu' }, [...document.querySelectorAll('nav a.extra')].map(a => h('a', { href: a.hash, onclick: () => dialog.close() }, a.textContent)), button('Settings', settingsDialog))], [])

/** A number beside the name of a page. */
function badge(name, text, alarm) {
  const link = document.querySelector(`nav a[href="#${name}"]`), old = link.querySelector('.badge')
  if (old?.textContent === String(text) && old.classList.contains('alarm') === !!alarm) return
  old?.remove()
  if (text !== '') link.append(h('span', { className: `badge ${alarm ? 'alarm' : ''}` }, text))
}

// The printer: a line on the queue page, and a page with its controls
let machine = {}, live = null
const strip = h('div'), panels = {}
const control = (el, what, value, kind) => run(el, async () => { await call('/api/control', { what, value, kind }); setTimeout(watch, 1200) })
const at = minutes => new Date(Date.now() + minutes * 6e4).toLocaleString('en-GB', { weekday: 'short', hour: '2-digit', minute: '2-digit' })
const doing = s => s.progress.text || (s.problem || (s.paused ? 'Paused' : s.busy ? s.stage || 'Printing' : { FINISH: 'Finished', FAILED: 'Stopped or failed' }[s.state] || 'Ready'))
const progressBar = s => h('div', { className: 'progress', role: 'progressbar', 'aria-valuenow': s.percent, 'aria-label': 'Print progress' }, h('div', { style: `width:${s.percent}%` }))

function printButtons(s) {
  if (!s.busy) return []
  const stop = button('Stop', () => confirm('Stop this print? It cannot be continued afterwards.') && control(stop, 'stop'), 'bad'), pause = button('Pause', () => control(pause, 'pause'))
  return [...(s.trouble ? s.trouble.answers.map(name => { const el = button(s.labels[name], () => control(el, 'answer', name, s.trouble.code), 'main'); return el }) : [pause]), stop]
}

/** Redraw a panel only if it changed, and never while someone types in it. */
function fill(el, data, content) {
  const key = JSON.stringify(data)
  if (el.key === key || (el.contains(document.activeElement) && document.activeElement.matches('input, select'))) return
  el.key = key
  el.replaceChildren(...content().flat().filter(Boolean))
}

async function watch() {
  const before = machine
  try { machine = { ...await call('/api/printer'), asked: true } } catch (e) { machine = { problem: e.message, progress: {}, asked: true } }
  const s = machine
  badge('printer', s.trouble ? '!' : s.busy ? `${s.percent}%` : '', s.trouble)
  strip.className = 'card strip'
  fill(strip, [doing(s), s.name, s.percent, s.minutes, s.progress, s.trouble, s.picture, s.slots, Object.keys(s.alerts || {})], () => [
    h('div', { className: 'head' }, h('div', { className: `state ${s.trouble || s.problem ? 'alarm' : s.busy ? 'ok' : ''}` }, doing(s)), h('a', { className: 'soft end', href: '#printer' }, 'Camera and controls')),
    s.busy && h('div', { className: 'spool' }, s.picture && h('img', { className: 'plate', alt: 'The plate', src: `/photo/${s.job}.png` }), h('div', {}, h('div', { className: 'percent' }, `${s.percent}%`), s.minutes > 0 && h('div', { className: 'soft' }, `${duration(s.minutes)} left, ready ${at(s.minutes)}`))),
    s.busy && h('div', { style: 'margin:12px 0' }, progressBar(s)), s.busy && h('p', { className: 'wrap' }, s.name),
    s.trouble && h('p', { className: 'bad wrap' }, s.trouble.text),
    s.progress.problem && h('p', { className: 'bad wrap' }, `Not printed: ${s.progress.problem}`),
    s.progress.later?.length > 0 && h('p', { className: 'note', style: 'margin-bottom:12px' }, `Did not fit on this plate, so it stays in the queue: ${s.progress.later.join(', ')}`),
    s.busy ? h('div', { className: 'bar', style: 'margin:0' }, printButtons(s)) : s.slots?.length > 0 && h('div', { className: 'loaded soft' }, 'Filament:', s.slots.map(slot => h('span', { title: `${capital(slot.colour) || 'Unknown colour'} ${slot.kind || slot.type}` }, dot(slot.hex), ` ${capital(slot.colour)}`)))])
  if (currentPage() === 'printer' && panels.now) drawPrinter(s)
  if (before.asked && !before.busy !== !s.busy && currentPage() === 'queue') await showQueue()  // a print started or ended
}

async function showPrinter() {
  await watch()
  if (currentPage() !== 'printer') return
  if (panels.now?.isConnected) return
  for (const name of ['now', 'heat', 'move', 'rack', 'news']) panels[name] = h('section', { className: `card ${name}` })
  live = h('img', { className: 'photo', alt: 'Live picture of the bed' })
  live.onerror = () => { if (live?.src.includes('/video')) live.alt = 'The camera does not answer.' }
  const light = panels.light = button('Light', () => control(light, 'light', !machine.light))
  page.replaceChildren(h('div', { className: 'control' }, h('div', {}, h('section', { className: 'card cam' }, live, light), panels.heat, panels.move), h('div', {}, panels.now, panels.rack, panels.news)))
  look()
  drawPrinter(machine)
}

/** The live picture only runs while someone can see it. */
function look() {
  if (!live) return
  const on = currentPage() === 'printer' && !document.hidden && !machine.problem
  if (on && !live.src.includes('/video')) live.src = `/video?${Date.now()}`
  if (!on) live.removeAttribute('src')
  if (currentPage() !== 'printer') live = null
}

function drawPrinter(s) {
  look()
  panels.light.textContent = s.light ? 'Light off' : 'Light on'
  for (const name of ['heat', 'move', 'rack']) panels[name].hidden = !!s.problem
  fill(panels.now, [doing(s), s.name, s.percent, s.minutes, s.layer, s.parts, s.trouble, s.progress], () => [
    h('div', { className: `state ${s.trouble || s.problem ? 'alarm' : s.busy ? 'ok' : ''}`, style: 'margin-bottom:12px' }, doing(s)),
    s.picture && h('img', { className: 'plate', alt: 'The plate', src: `/photo/${s.job}.png` }),
    !s.problem && s.name && h('p', { className: 'wrap' }, s.name),
    s.busy && progressBar(s),
    s.busy && h('p', { className: 'soft', style: 'margin-top:8px' }, [`${s.percent}%`, s.layers && `layer ${s.layer} of ${s.layers}`, s.minutes && `${duration(s.minutes)} left, ready ${at(s.minutes)}`].filter(Boolean).join(' · ')),
    s.trouble && h('p', { className: 'bad wrap' }, s.trouble.text),
    s.progress.problem && h('p', { className: 'bad wrap' }, `Not printed: ${s.progress.problem}`),
    s.busy && h('div', { className: 'bar' }, printButtons(s)),
    s.parts?.length > 1 && h('ul', {}, s.parts.map((part, n) => {
      const skip = button('Skip', () => confirm(`Skip ${part.name}${part.place ? `, ${part.place}` : ''}? The printer leaves it out and prints the others. It cannot be continued afterwards.`) && run(skip, async () => { await call('/api/skip', { job: s.job, part: n }); say('Skipped.'); await watch() }))
      return h('li', { className: 'slot' }, h('span', { className: 'wrap grow' }, part.name, h('span', { className: 'soft' }, part.place && ` · ${part.place}`)), part.state ? h('span', { className: 'soft' }, part.state) : part.ids.length > 0 && skip)
    }))])
  if (s.problem) return
  const degrees = (text, what, [now, goal], most) => {
    const el = h('input', { type: 'number', min: 0, max: most, value: goal, 'aria-label': `${text} target in °C`, onchange: () => control(el, what, Number(el.value)).then(() => el.blur()) })
    return h('div', { className: 'slot' }, h('span', { className: 'grow' }, text), h('strong', { className: 'number' }, `${now} °C`), el)
  }
  const choice = (text, value, options, what) => { const el = h('select', { 'aria-label': text, onchange: () => control(el, what, el.value).then(() => el.blur()) }, options.map(([v, t]) => h('option', { value: v, selected: v === String(value) }, t))); return h('div', { className: 'slot' }, h('span', { className: 'grow' }, text), el) }
  fill(panels.heat, [s.nozzle, s.bed, s.chamber, s.fans, s.speed, s.spaghetti], () => [h('h3', {}, 'Heat, fans and speed'),
    degrees('Nozzle', 'nozzle', s.nozzle, 300), degrees('Bed', 'bed', s.bed, 110), h('div', { className: 'slot' }, h('span', { className: 'grow' }, 'Chamber'), h('strong', { className: 'number' }, `${s.chamber} °C`)),
    s.fans.map(fan => { const el = h('input', { type: 'range', min: 0, max: 100, step: 10, value: fan.speed, 'aria-label': `${fan.name} fan`, onchange: () => control(el, 'fan', Number(el.value), fan.id).then(() => el.blur()) }); return h('div', { className: 'slot' }, h('span', { className: 'grow' }, `${fan.name} fan`), el, h('span', { className: 'number' }, `${fan.speed}%`)) }),
    choice('Speed', s.speed, Object.entries(s.speeds), 'speed'),
    choice('Spaghetti detection', s.spaghetti, [['off', 'Off'], ['low', 'Low'], ['medium', 'Medium'], ['high', 'High']], 'spaghetti')])
  fill(panels.move, [s.busy, s.homed], () => {
    const step = (text, axis, value, label, place) => { const el = h('button', { type: 'button', style: `grid-area:${place}`, disabled: s.busy || !s.homed, 'aria-label': label, title: label, onclick: () => control(el, 'move', value, axis) }, text); return el }
    const home = h('button', { type: 'button', className: 'main', style: 'grid-area:3/3', disabled: s.busy, onclick: () => confirm('Home the printer? The head and the bed move. Make sure that nothing is in the way.') && control(home, 'home') }, 'Home')
    return [h('h3', {}, 'Move'), h('div', { className: 'moves' }, step('↑ 10', 'Y', 10, 'Head 10 mm back', '1/3'), step('↑ 1', 'Y', 1, 'Head 1 mm back', '2/3'), step('← 10', 'X', -10, 'Head 10 mm left', '3/1'), step('← 1', 'X', -1, 'Head 1 mm left', '3/2'), home,
      step('→ 1', 'X', 1, 'Head 1 mm right', '3/4'), step('→ 10', 'X', 10, 'Head 10 mm right', '3/5'), step('↓ 1', 'Y', -1, 'Head 1 mm forward', '4/3'), step('↓ 10', 'Y', -10, 'Head 10 mm forward', '5/3'),
      step('↑ 10', 'Z', -10, 'Bed 10 mm up', '1/7'), step('↑ 1', 'Z', -1, 'Bed 1 mm up', '2/7'), h('span', { className: 'soft', style: 'grid-area:3/7' }, 'Bed'), step('↓ 1', 'Z', 1, 'Bed 1 mm down', '4/7'), step('↓ 10', 'Z', 10, 'Bed 10 mm down', '5/7')),
      h('p', { className: 'soft' }, s.busy ? 'Not while it prints.' : s.homed ? 'In millimetres.' : 'Press Home first: the printer does not know where its head is.')]
  })
  fill(panels.rack, s.slots, () => [h('h3', {}, 'Filament'), ...s.slots.map(slot => h('div', { className: 'slot' }, dot(slot.hex), h('span', { className: 'grow' }, `${slot.place.slot_id + 1}. ${capital(slot.colour) || 'Unknown colour'} ${slot.kind || slot.type}`), slot.grams !== null && h('span', { className: 'soft' }, `${slot.grams} g`), h('span', { className: `pill ${slot.ready ? 'good' : ''}` }, slot.ready ? 'Loaded' : 'Not loaded')))])
  fill(panels.news, s.alerts, () => [h('h3', {}, 'Messages from the printer'), ...(Object.values(s.alerts).length ? Object.values(s.alerts).map(text => h('p', { className: 'wrap' }, text)) : [h('p', { className: 'soft' }, 'None.')])])
}
setInterval(() => { if (!document.hidden) watch() }, 3000)
document.addEventListener('visibilitychange', look)

// Bambu Studio on the server
async function showStudio() {
  if (!studio) return
  const { state, problem } = await call('/api/studio')
  power = state
  if (problem) say(problem, true)
  const set = async (on, el) => {
    say(on ? STARTING : 'Stopping Bambu Studio…', true)
    if (await run(el, async () => { await call('/api/studio', { on }); return true })) say(on ? 'Bambu Studio is running.' : 'Bambu Studio is stopped.')
    await showStudio()
  }
  const start = button('Start Bambu Studio', () => set(true, start))
  const stop = button('Stop', () => confirm('Stop Bambu Studio on the server? Its windows close, and changes you did not save there are lost. Wait until a print you are sending has arrived at the printer.') && set(false, stop))
  stop.setAttribute('aria-label', 'Stop Bambu Studio')
  $('studio').replaceChildren(...(state === 'stopped' ? [start] : [h('a', { href: studio, target: 'studio' }, 'Bambu Studio'), state && stop].filter(Boolean)))
}

// Pages
const pages = { queue: showQueue, printer: showPrinter, stock: showStock, orders: showOrders, models: showModels, filament: showFilament, stats: showStats }
const currentPage = () => pages[location.hash.slice(1)] ? location.hash.slice(1) : 'queue'
async function load() {
  for (const link of document.querySelectorAll('nav a')) link.hash === `#${currentPage()}` ? link.setAttribute('aria-current', 'page') : link.removeAttribute('aria-current')
  tip.hidden = true
  $('title').textContent = document.querySelector('nav a[aria-current]').firstChild.nextSibling.textContent
  showStudio().catch(() => {})
  await run($('refresh'), pages[currentPage()])
}
addEventListener('hashchange', () => { look(); page.replaceChildren(h('p', { className: 'empty' }, 'Loading…')); load() })
$('refresh').onclick = load
$('refresh').append(icon('refresh'))
for (const el of document.querySelectorAll('nav a, nav button')) el.prepend(icon(el.id || el.hash.slice(1)))
setInterval(() => { if (currentPage() === 'queue' && !dialog.open) load() }, 5 * 60 * 1000)
page.append(h('p', { className: 'empty' }, 'Loading…'))
call('/api/settings').then(data => {
  ({ colours, studio, reasons, costs } = data)
  load()
}, e => say(e.message, true))
