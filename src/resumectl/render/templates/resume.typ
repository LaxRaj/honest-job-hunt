// resumectl — single-column, ATS-safe resume template.
// Data arrives as JSON strings via `--input data=...` and `--input layout=...`.
// Rules: no tables, no columns, no graphics; right alignment via #h(1fr) only.

#let data = json(bytes(sys.inputs.at("data")))
#let L = json(bytes(sys.inputs.at("layout", default: "{}")))
#let body-pt = L.at("body_pt", default: 10.0) * 1pt
#let name-pt = L.at("name_pt", default: 17.0) * 1pt
#let header-pt = L.at("header_pt", default: 10.5) * 1pt
#let margin = L.at("margin_in", default: 0.55) * 1in
#let lh = L.at("line_height", default: 1.15)
#let g = L.at("gap", default: 1.0)

#set document(title: data.contact.name + " — Resume", author: data.contact.name)
#set page(paper: "us-letter", margin: margin)
#set text(font: ("Inter", "Calibri", "Arial", "Helvetica"), size: body-pt, lang: "en", hyphenate: false)
// leading = gap between lines; (lh - 1) em plus the font's own descent ≈ target line height
#set par(leading: (lh - 0.52) * 1em, spacing: 0.3em * g, justify: false)
#show link: set text(fill: rgb("#1f3a8a"))

#let clean(url) = {
  let t = url.replace(regex("^[a-zA-Z]+://"), "").replace(regex("^www\\."), "")
  t.trim("/", at: end)
}
#let href(url) = if url.starts-with("mailto:") or url.contains("://") { url } else { "https://" + url }
#let drange(s, e) = {
  let s = if s == none { "" } else { s }
  let e = if e == none { "" } else { e }
  if s != "" and e != "" { s + " – " + e } else { s + e }
}

#let section(title) = block(
  above: 0.85em * g, below: 0.45em * g, sticky: true, width: 100%,
  inset: (bottom: 2.5pt), stroke: (bottom: 0.6pt + rgb("#444444")),
)[#text(size: header-pt, weight: "bold")[#upper(title)]]

#let row(left-bold, left-rest, right) = block(above: 0.45em * g, below: 0.25em * g, sticky: true)[
  #strong(left-bold)#left-rest #h(1fr) #right
]

#let entry(e) = {
  let rest = if e.organization != "" { ", " + e.organization } else { "" }
  if e.at("location", default: none) != none { rest = rest + " — " + e.location }
  row(e.title, rest, drange(e.start_date, e.end_date))
  for b in e.bullets {
    block(above: 0.2em * g, below: 0.2em * g, inset: (left: 0.2in))[
      #place(dx: -0.13in)[•]#b.text
    ]
  }
}

// ---------------------------------------------------------------- name + contact (body, not header)
#align(center)[
  #text(size: name-pt, weight: "bold")[#data.contact.name]
  #v(-0.2em)
  #{
    let c = data.contact
    let items = ()
    if c.at("email", default: none) != none { items.push(link("mailto:" + c.email)[#c.email]) }
    if c.at("phone", default: none) != none { items.push([#c.phone]) }
    if c.at("location", default: none) != none { items.push([#c.location]) }
    for (label, url) in c.at("links", default: (:)) {
      if url != "" { items.push(link(href(url))[#clean(url)]) }
    }
    items.map(it => box(it)).join([ | ])
  }
]

#if data.at("summary", default: none) != none and data.summary != "" {
  section("Summary")
  par[#data.summary]
}

#if data.skills.len() > 0 {
  section("Skills")
  for cat in data.skills {
    block(above: 0.3em * g, below: 0.3em * g)[#strong(cat.category + ":") #cat.skills.join(", ")]
  }
}

#if data.experience.len() > 0 {
  section("Experience")
  for e in data.experience { entry(e) }
}

#if data.projects.len() > 0 {
  section("Projects")
  for e in data.projects { entry(e) }
}

#if data.education.len() > 0 {
  section("Education")
  for ed in data.education {
    let rest = if ed.at("location", default: none) != none { " — " + ed.location } else { "" }
    row(ed.institution, rest, drange(ed.at("start_date", default: none), ed.at("end_date", default: none)))
    let fos = ed.at("field_of_study", default: none)
    let line = if fos != none { ed.degree + ", " + fos } else { ed.degree }
    let extras = ()
    if ed.at("gpa", default: none) != none { extras.push("GPA: " + ed.gpa) }
    for d in ed.at("details", default: ()) { extras.push(d) }
    if extras.len() > 0 { line = line + " · " + extras.join(" · ") }
    block(above: 0.15em * g, below: 0.2em * g)[#line]
  }
}
