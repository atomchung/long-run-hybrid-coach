// Draw the field's mascot sprites from the PacePal watch face's own cyclops code, so both
// products show one character. Run from any directory where playwright-core is installed:
//   node render_sprites.cjs <journey-watch-face>/tools/cyclops <output directory>
// Body sprites are a 159 x 136 box with the feet at (108, 125); speed forms are 256 x 146 with
// the ground at y 116. The field shows both at 0.72 (resources/drawables/sprites.xml).
const fs = require('node:fs'), path = require('node:path')
const { chromium } = require(require.resolve('playwright-core', { paths: [process.cwd(), process.argv[2]] }))
const [, , cyclops, out] = process.argv

function drawAll() {
  const BODY = [159, 136], RIDE = [256, 146], CREAM = '#F1E6D0', result = {}
  function sheet([w, h], draw) {
    const a = canvas(w); a.height = h
    c = a.getContext('2d', { willReadFrequently: true }); c.lineJoin = 'round'; c.lineCap = 'round'
    eye = { x: 0, y: 0, close: 0, b: 0 }
    draw(); return a.toDataURL().split(',')[1]
  }
  // The watch face's walk stands on (214, 330).
  function stand(x, y, k, turn, draw) { tr(x, y, k, turn); c.translate(-214, -330); draw(); end() }
  const K = 1.12
  // A run at one frame a second reads only when neighbours differ: two planted strides and two
  // in the air, leaning forward.
  const stride = [[1, 0, .05], [3, -11, .09], [5, 0, .05], [7, -11, .09]]
  stride.forEach(([step, lift, lean], i) => {
    result['run_p' + i] = sheet(BODY, () => {
      if (lift) dot(108, 126, 26, '#2A2620', 3)
      stand(108, 125 + lift, K, lean, () => walkArt(step, 'r'))
    })
  })
  result.walk_0 = sheet(BODY, () => stand(108, 125, K, 0, () => walkArt(1, '')))
  result.walk_1 = sheet(BODY, () => stand(108, 125, K, 0, () => walkArt(5, '')))
  result.stand = sheet(BODY, () => stand(108, 125, K, 0, () => walkArt(0, 'r')))
  result.cheer = sheet(BODY, () => stand(108, 120, .98, 0, () => leapArt(true)))
  const posed = renderSprite({ name: 'pose_rest', z: 454 })
  result.sit = { posed: posed.png, w: posed.box[2], h: posed.box[3] }

  function wheel(x, y, r, turn) {
    dot(x, y, r, CREAM); dot(x, y, r - 4, '#130E0E')
    for (let i = 0; i < 3; i++) { const a = turn + i * PI / 3; stroke(`M${x - (r - 3) * cos(a)} ${y - (r - 3) * sin(a)}L${x + (r - 3) * cos(a)} ${y + (r - 3) * sin(a)}`, CREAM, 2) }
    dot(x, y, 3, '#FF7A6B')
  }
  function wind(ys, x, w) { ys.forEach((y, i) => stroke(`M${x + i % 2 * 9} ${y}h${w - i % 2 * 12}`, '#8A806E', 3)) }
  for (const f of [0, 1]) {
    result['scooter_' + f] = sheet(RIDE, () => {
      wind(f ? [44, 62, 80] : [52, 70, 88], 14, 40)
      stroke('M196 98L184 22', '#130E0E', 11); stroke('M196 98L184 22', CREAM, 6); stroke('M170 24L198 19', CREAM, 6)
      stroke('M96 101H198', CREAM, 8)
      wheel(98, 106, 10, f * .5); wheel(200, 106, 10, f * .5)
      stand(142, 97 - f * 2, .94, .07, () => walkArt(f ? 1 : 0, 'r'))
    })
    result['boxcar_' + f] = sheet(RIDE, () => {
      const up = f * 2
      stand(134, 94 - up, .94, 0, () => walkArt(0, 'r'))
      box(66, 74 - up, 142, 32, 5, '#C79A62'); box(66, 74 - up, 142, 8, 4, '#E0B77D')
      stroke(`M96 ${85 - up}v16`, '#8E6A3E', 2.5); stroke(`M176 ${85 - up}v16`, '#8E6A3E', 2.5)
      dot(203, 90 - up, 5, '#FFD47C')
      wheel(94, 104, 12, f * .5); wheel(180, 104, 12, f * .5)
      for (let i = 0; i < 3; i++) dot(50 - i * 15, 98 - i * 5 - f * 3, 6 - i * 1.4, '#8A806E')
    })
    result['cape_' + f] = sheet(RIDE, () => {
      const t = f * 9
      const cape = `M150 48Q96 ${56 + t} 34 ${92 - t}Q44 ${104 - t} 36 ${122 - t}Q100 ${120 + t / 2} 152 92Z`
      stroke(cape, '#130E0E', 5); shape(cape, CREAM)
      stroke(`M140 62Q92 ${72 + t} 52 ${98 - t}`, '#C9BBA0', 3); stroke(`M142 78Q98 ${92 + t} 54 ${112 - t}`, '#C9BBA0', 3)
      stand(166, 118 - f * 4, 1, .3, () => leapArt(true))
    })
  }
  return result
}

;(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROME || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome' })
  try {
    const page = await browser.newPage()
    page.on('pageerror', error => { throw error })
    await page.addScriptTag({ content: ['body', 'side', 'cards', 'camp', 'notices', 'turn'].map(n => fs.readFileSync(path.join(cyclops, n + '.js'), 'utf8')).join('\n') })
    const drawn = await page.evaluate(`(${drawAll})()`)
    // The seated pose is trimmed by the watch face's renderer; seat it in the body box.
    drawn.sit = await page.evaluate(async sit => {
      const image = new Image(); image.src = sit.posed; await image.decode()
      const a = canvas(159); a.height = 136
      const k = Math.min(96 / sit.w, 104 / sit.h), g = a.getContext('2d')
      g.drawImage(image, 108 - sit.w * k / 2, 126 - sit.h * k, sit.w * k, sit.h * k)
      return a.toDataURL().split(',')[1]
    }, drawn.sit)
    for (const [name, data] of Object.entries(drawn)) fs.writeFileSync(path.join(out, name + '.png'), Buffer.from(data, 'base64'))
    console.log('Rendered', Object.keys(drawn).length, 'sprites')
  } finally { await browser.close() }
})().catch(error => { console.error(error); process.exitCode = 1 })
