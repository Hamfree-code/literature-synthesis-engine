"""Mapeo manual de la web de cita previa de extranjería.

Abre un navegador visible. TÚ navegas, rellenas y resuelves el captcha; el
script solo mira. Cada vez que pulsas Enter en la terminal guarda la pantalla
actual, sin tus datos, en mapeo/<fecha>/.

Instalación (una vez):
    pip install playwright
    playwright install chromium

Uso:
    python mapear_citaprevia.py

El script no hace clic, no escribe, no envía formularios, no responde a los
avisos de la web y no hace peticiones propias, salvo abrir la página inicial.
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import re
import sys
import threading
import unicodedata
from datetime import datetime
from html import escape
from html.parser import HTMLParser
from pathlib import Path

URL_INICIAL = "https://icp.administracionelectronica.gob.es/icpplus/index.html"
CARPETA = Path(__file__).resolve().parent / "mapeo"
OCULTO = "[OCULTO]"
ESPERA_S = 20  # máximo por captura; un aviso abierto en la web la bloquea

# ── Ocultación de datos personales ───────────────────────────────────────

# Partículas de apellidos: solas no identifican y taparían media página.
PARTICULAS = {"de", "del", "la", "las", "los", "el", "y", "e", "i", "da", "do",
              "dos", "das", "di", "al", "san", "santa", "van", "von"}
SEPARADOR = r"(?:\s|&nbsp;|%20|%2C|[+,._\-])*"
ACENTOS = "\u0300\u0301\u0302\u0303\u0308\u030a\u0327"
CAMPO_NOMBRE = re.compile(r"citado|nombre|apell", re.I)
CAMPO_CAPTCHA = re.compile(r"captcha", re.I)
SELECT_PERSONAL = re.compile(r"pa[ií]s|nacional", re.I)
TIPOS_CON_TEXTO_PROPIO = {"submit", "button", "reset", "image", "radio", "checkbox"}


def _sin_acentos(texto: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", texto)
                   if not unicodedata.combining(c))


def _patron_letra(letra: str) -> str:
    """Una letra con o sin acento, también como \\u00f1 o %C3%B1."""
    base = _sin_acentos(letra).lower()
    if not ("a" <= base <= "z"):
        return re.escape(letra)
    formas = {base}
    for acento in ACENTOS:
        compuesta = unicodedata.normalize("NFC", base + acento)
        for forma in (compuesta, compuesta.upper()):
            if len(forma) == 1:
                formas |= {forma, f"\\u{ord(forma):04x}",
                           "".join(f"%{b:02X}" for b in forma.encode())}
    # El acento suelto detrás cubre el texto en forma descompuesta (NFD).
    return ("(?:" + "|".join(re.escape(f) for f in sorted(formas, key=len, reverse=True))
            + f")[{ACENTOS}]?")


def _patron_palabra(palabra: str) -> str:
    return "".join(_patron_letra(c) for c in palabra)


class Ocultador:
    """Reconoce los datos personales. Solo viven en memoria."""

    def __init__(self, nie: str = "", nombre: str = "", telefono: str = "",
                 email: str = "") -> None:
        # Cualquier NIE o DNI, aunque no sea el declarado (p. ej. por una errata).
        self._nombres: list[str] = []
        self._patrones: list[str] = [
            r"(?<![A-Za-z0-9])[XYZ][\s.\-]?\d{7}[\s.\-]?[A-Z](?![A-Za-z0-9])",
            r"(?<![A-Za-z0-9])\d{8}[\s.\-]?[A-Z](?![A-Za-z0-9])",
        ]
        if nie := re.sub(r"[\s.\-]", "", nie):
            self._patrones.append(r"[\s.\-]*".join(map(re.escape, nie)))
        digitos = re.sub(r"\D", "", telefono)
        if len(digitos) > 9:
            digitos = re.sub(r"^(?:00)?34(?=\d{9}$)", "", digitos)
        if digitos:
            self._patrones.append(r"(?<!\d)(?:(?:\+|%2B|00)?34[\s.\-]*)?"
                                  + r"[\s.\-()]*".join(digitos) + r"(?!\d)")
        if email := email.strip():
            self._patrones.append(r"(?:@|%40|\\u0040)".join(
                re.escape(p) for p in email.split("@")))
        self._compilar()
        self.anadir_nombre(nombre)

    def _compilar(self) -> None:
        # Los nombres al final: si no, "ana" partiría "ana@..." antes que el email.
        self._regex = re.compile(
            "|".join(f"(?:{p})" for p in self._patrones + self._nombres), re.I)

    def anadir_nombre(self, nombre: str) -> None:
        palabras = re.findall(r"[^\W\d_]+", unicodedata.normalize("NFC", nombre))
        if not palabras:
            return
        nuevos = [SEPARADOR.join(map(_patron_palabra, palabras))]
        nuevos += [_patron_palabra(p) for p in palabras
                   if len(p) > 1 and p.lower() not in PARTICULAS]
        for p in nuevos:
            p = rf"(?<![^\W\d_]){p}(?![^\W\d_])"
            if p not in self._nombres:
                self._nombres.append(p)
        self._compilar()

    def anadir_literal(self, valor: str) -> None:
        valor = valor.strip()
        if len(valor) < 4:
            return
        p = rf"(?<!\w){re.escape(valor)}(?!\w)"
        if p not in self._patrones:
            self._patrones.append(p)
            self._compilar()

    def contiene(self, texto: str) -> bool:
        return bool(self._regex.search(texto))

    def texto(self, texto: str) -> str:
        return self._regex.sub(OCULTO, texto)

    def todo(self, dato):
        """Aplica texto() a cualquier estructura JSON."""
        if isinstance(dato, str):
            return self.texto(dato)
        if isinstance(dato, list):
            return [self.todo(d) for d in dato]
        if isinstance(dato, dict):
            return {k: self.todo(v) for k, v in dato.items()}
        return dato

    def url(self, url: str) -> str:
        return self.texto(re.sub(r"(;jsessionid=)[^?#/&\"']*", r"\1" + OCULTO, url,
                                 flags=re.I))


class _LimpiadorHTML(HTMLParser):
    """Reescribe el HTML ocultando textos, atributos y valores de campos."""

    def __init__(self, oc: Ocultador) -> None:
        super().__init__(convert_charrefs=True)
        self.oc, self.salida, self.visible = oc, [], []
        self._crudo = self._textarea = self._select_personal = False

    def _etiqueta(self, tag, attrs, cierre):
        d = {k: v or "" for k, v in attrs}
        if tag == "select":
            self._select_personal = bool(SELECT_PERSONAL.search(
                d.get("name", "") + d.get("id", "")))
        tapar_valor = (tag == "input" and
                       d.get("type", "text").lower() not in TIPOS_CON_TEXTO_PROPIO)
        partes = [tag]
        for k, v in attrs:
            if tag == "option" and k == "selected" and self._select_personal:
                continue
            if v is None:
                partes.append(k)
                continue
            v = OCULTO if (k == "value" and tapar_valor and v) else self.oc.url(v)
            partes.append(f'{k}="{escape(v)}"')
        self.salida.append("<" + " ".join(partes) + cierre)

    def handle_starttag(self, tag, attrs):
        self._etiqueta(tag, attrs, ">")
        self._crudo = tag in ("script", "style")
        self._textarea = tag == "textarea"

    def handle_startendtag(self, tag, attrs):
        self._etiqueta(tag, attrs, "/>")

    def handle_endtag(self, tag):
        self.salida.append(f"</{tag}>")
        self._crudo = self._textarea = False
        if tag == "select":
            self._select_personal = False

    def handle_data(self, data):
        if self._textarea:
            data = OCULTO if data.strip() else data
        limpio = self.oc.url(data)
        self.salida.append(limpio if self._crudo else escape(limpio, quote=False))
        if not self._crudo:
            self.visible.append(limpio)

    def handle_comment(self, data):
        self.salida.append(f"<!--{self.oc.url(data)}-->")

    def handle_decl(self, decl):
        self.salida.append(f"<!{decl}>")


def limpiar_html(html: str, oc: Ocultador) -> str | None:
    """HTML sin datos personales, o None si queda alguno partido en etiquetas."""
    p = _LimpiadorHTML(oc)
    p.feed(html)
    p.close()
    return None if oc.contiene("".join(p.visible)) else "".join(p.salida)


# ── Lectura de la página (solo lectura: no cambia nada en ella) ──────────

JS_LEER = r"""() => {
  const visible = e => { const r = e.getBoundingClientRect(), s = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const txt = s => (s || '').replace(/\s+/g, ' ').trim();
  const cuantos = s => { try { return document.querySelectorAll(s).length; } catch { return 0; } };
  const xpath = e => { const p = []; for (; e && e.nodeType === 1; e = e.parentElement) {
      let i = 1; for (let s = e.previousElementSibling; s; s = s.previousElementSibling)
        if (s.localName === e.localName) i++;
      p.unshift(`*[local-name()='${e.localName}'][${i}]`); } return '/' + p.join('/'); };
  const etiqueta = e => txt([...(e.labels || [])].map(l => l.innerText).join(' ')) ||
    txt(e.getAttribute('aria-label')) ||
    txt((e.getAttribute('aria-labelledby') || '').split(/\s+/)
      .map(i => i && document.getElementById(i)?.innerText || '').join(' '));
  const PROPIO = ['submit', 'button', 'reset', 'image'];
  const selectores = (e, texto) => { const t = e.localName, c = [];
    const q = v => '"' + v.replace(/["\\]/g, '\\$&') + '"';
    if (e.id) c.push('#' + CSS.escape(e.id));
    if (e.name) c.push(`${t}[name=${q(e.name)}]`);
    if (e.name && e.type === 'radio') c.push(`${t}[name=${q(e.name)}][value=${q(e.value)}]`);
    if (t === 'input' && PROPIO.includes(e.type) && e.value) c.push(`input[value=${q(e.value)}]`);
    const r = c.map(s => ({selector: s, coincidencias: cuantos(s)}));
    if (texto && (t === 'a' || t === 'button')) r.push({selector: `${t}:text-is(${q(texto)})`,
      coincidencias: [...document.querySelectorAll(t)].filter(x => txt(x.innerText) === texto).length});
    return r; };

  const controles = [], tecleado = [], tapar = [];
  for (const e of document.querySelectorAll(
      'input,select,textarea,button,a,[role=button],[contenteditable=true]')) {
    const t = e.localName, tipo = (e.type || '').toLowerCase();
    const esBoton = ['button', 'a'].includes(t) || e.getAttribute('role') === 'button' ||
      (t === 'input' && PROPIO.includes(tipo));
    const escribible = t === 'textarea' || e.isContentEditable ||
      (t === 'input' && ![...PROPIO, 'radio', 'checkbox', 'hidden'].includes(tipo));
    const texto = esBoton ? txt(t === 'input' ? (e.value || e.alt) : e.innerText) : '';
    const c = {clase: esBoton ? (t === 'a' ? 'enlace' : 'boton') : t === 'select' ? 'desplegable' : 'campo',
      etiqueta_html: t, tipo, id: e.id || '', name: e.getAttribute('name') || '',
      etiqueta: etiqueta(e), texto, visible: visible(e), desactivado: !!e.disabled,
      obligatorio: !!e.required || e.getAttribute('aria-required') === 'true',
      solo_lectura: !!e.readOnly, placeholder: e.placeholder || '',
      longitud_maxima: e.maxLength > 0 ? e.maxLength : null,
      title: e.title || '', onclick: e.getAttribute('onclick') || '',
      href: t === 'a' ? e.getAttribute('href') || '' : '',
      selectores: selectores(e, texto)};
    if (t === 'select') c.opciones = [...e.options].map(o => ({texto: txt(o.text), valor: o.value}));
    if (['radio', 'checkbox'].includes(tipo)) c.valor = e.value;
    controles.push(c);
    if (escribible) {
      if (visible(e)) tapar.push(xpath(e));
      if (e.value) tecleado.push({campo: `${e.id} ${e.name}`, valor: e.value});
    }
    if (t === 'select' && visible(e) && /pa[ií]s|nacional/i.test(e.id + e.name)) tapar.push(xpath(e));
  }

  // Elementos con texto propio, para que Python busque en ellos datos personales.
  const textos = [];
  for (const e of document.body ? document.body.querySelectorAll('*') : []) {
    if (['SCRIPT', 'STYLE', 'NOSCRIPT', 'OPTION'].includes(e.tagName)) continue;
    const t = e.localName === 'input' ? e.value : e.innerText || e.textContent;
    if (t && t.trim() && visible(e)) textos.push([xpath(e), t]);
  }

  const captcha = [...document.querySelectorAll('*')].filter(e =>
      /captcha|turnstile/i.test([e.id, e.getAttribute('class'), e.getAttribute('name'),
        e.getAttribute('src'), e.getAttribute('alt')].join(' ')))
    .map(e => ({etiqueta_html: e.localName, id: e.id, name: e.getAttribute('name') || '',
      class: e.getAttribute('class') || '', src: (e.getAttribute('src') || '').slice(0, 200),
      visible: visible(e)}));

  return {titulo: document.title, texto: document.body ? document.body.innerText : '',
    controles, captcha, tapar, textos, tecleado,
    formularios: [...document.forms].map(f => ({id: f.id, name: f.getAttribute('name') || '',
      method: f.method, action: f.getAttribute('action') || ''}))};
}"""


def _elementos_a_tapar(lectura: dict, oc: Ocultador) -> set[str]:
    con_datos = [x for x, t in lectura["textos"] if oc.contiene(t)]
    # Solo el elemento más interno; si no, se taparía la página entera.
    internos = {x for x in con_datos
                if not any(o.startswith(x + "/") for o in con_datos)}
    return internos | set(lectura["tapar"])


async def _leer_marcos(page, oc: Ocultador) -> list[tuple]:
    marcos = []
    for frame in page.frames:
        if frame is not page.main_frame and frame.url in ("", "about:blank"):
            continue
        try:
            lectura = await frame.evaluate(JS_LEER)
        except Exception:
            if frame is page.main_frame:
                raise
            continue  # marco que desaparece mientras se lee
        # Lo que has escrito se oculta también si la web lo repite después.
        for t in lectura.pop("tecleado"):
            if CAMPO_CAPTCHA.search(t["campo"]):
                continue
            oc.anadir_literal(t["valor"])
            if CAMPO_NOMBRE.search(t["campo"]):
                oc.anadir_nombre(t["valor"])
        marcos.append((frame, lectura))
    return marcos


async def capturar(page, oc: Ocultador, base: Path) -> dict:
    """Guarda base.png y base.html y devuelve la ficha de la pantalla."""
    imagen = None
    for _ in range(3):
        marcos = await _leer_marcos(page, oc)
        antes = [(f.url, _elementos_a_tapar(l, oc)) for f, l in marcos]
        mascaras = [f.locator("xpath=" + x)
                    for (f, _l), (_u, xs) in zip(marcos, antes) for x in sorted(xs)]
        # La imagen se tapa antes de existir como archivo: aquí solo hay memoria.
        candidata = await page.screenshot(full_page=True, mask=mascaras,
                                          mask_color="#000000")
        despues = [(f.url, _elementos_a_tapar(l, oc))
                   for f, l in await _leer_marcos(page, oc)]
        if antes == despues:  # nada se movió: las máscaras son las correctas
            imagen = candidata
            break
        await asyncio.sleep(1)

    avisos, archivos_html, salida_marcos = [], [], []
    if imagen:
        base.with_suffix(".png").write_bytes(imagen)
    else:
        avisos.append("Captura NO guardada: la página cambiaba y no era seguro taparla.")
    for i, (frame, lectura) in enumerate(marcos):
        html = limpiar_html(await frame.content(), oc)
        nombre = base.name + (f"_marco{i}" if i else "") + ".html"
        if html is None:
            avisos.append(f"{nombre} NO guardado: quedaba un dato personal partido en etiquetas.")
        else:
            (base.parent / nombre).write_text(html, encoding="utf-8")
            archivos_html.append(nombre)
        for c in lectura["controles"]:
            c["href"] = oc.url(c["href"])
        for f in lectura["formularios"]:
            f["action"] = oc.url(f["action"])
        for c in lectura["captcha"]:
            c["src"] = oc.url(c["src"])
        lectura.pop("tapar")
        lectura.pop("textos")
        salida_marcos.append({"url": oc.url(frame.url), **oc.todo(lectura)})
    return {"url": oc.url(page.url), "captura": base.name + ".png" if imagen else None,
            "html": archivos_html, "avisos_script": avisos, "marcos": salida_marcos}


# ── Terminal ─────────────────────────────────────────────────────────────

def pedir_datos() -> Ocultador:
    print("Datos a ocultar. No se ven al escribir, no se guardan y no se envían a la web.")
    print("Escríbelos igual que en el formulario. Enter en blanco = omitir.\n")
    reglas = [("NIE", r"[XYZ]\d{7}[A-Z]"), ("Nombre y apellidos", r".*[^\W\d_]{2}.*"),
              ("Teléfono", r"(\+|00)?\d{9,15}"), ("Email", r"[^@\s]+@[^@\s]+\.[^@\s]+")]
    valores = []
    for nombre, regla in reglas:
        while True:
            v = getpass.getpass(f"  {nombre}: ").strip()
            compacto = v if nombre.startswith("Nombre") else re.sub(r"[\s.\-]", "", v) \
                if nombre != "Email" else v
            if v and not re.fullmatch(regla, compacto, re.I):
                print("    No tiene el formato esperado. Repítelo (o Enter para omitir).")
                continue
            if not v:
                print(f"    OJO: sin {nombre}, solo se tapará en los campos del formulario.")
            valores.append(v)
            break
    return Ocultador(*valores)


def leer_terminal(cola: asyncio.Queue, bucle: asyncio.AbstractEventLoop) -> None:
    def hilo():
        for linea in sys.stdin:
            bucle.call_soon_threadsafe(cola.put_nowait, linea.strip())
        bucle.call_soon_threadsafe(cola.put_nowait, "s")
    threading.Thread(target=hilo, daemon=True).start()


async def recorrido(oc: Ocultador, url: str) -> None:
    from playwright.async_api import async_playwright

    carpeta = CARPETA / datetime.now().strftime("%Y-%m-%d_%H%M%S")
    carpeta.mkdir(parents=True)
    pantallas: list[dict] = []
    dialogos: list[dict] = []
    tareas: set[asyncio.Task] = set()
    cola: asyncio.Queue[str] = asyncio.Queue()

    def al_dialogo(d) -> None:
        # Se apunta y se deja abierto: lo aceptas o cancelas tú en el navegador.
        dialogos.append({"tipo": d.type, "mensaje": d.message})
        print(f"\n  La web muestra un aviso ({d.type}). Respóndelo tú en el navegador.")

    async def guardar_descarga(d) -> None:
        # El justificante lleva tus datos: va a tus Descargas, no a mapeo/.
        destino = Path.home() / "Downloads"
        destino = destino if destino.is_dir() else Path.home()
        ruta = destino / f"{datetime.now():%Y%m%d_%H%M%S}_{Path(d.suggested_filename).name}"
        try:
            await d.save_as(ruta)
            print(f"\n  Descarga guardada fuera de mapeo/: {ruta}")
        except Exception as e:
            print(f"\n  No se pudo guardar la descarga: {type(e).__name__}")

    def al_descargar(d) -> None:
        t = asyncio.create_task(guardar_descarga(d))
        tareas.add(t)
        t.add_done_callback(tareas.discard)

    async with async_playwright() as p:
        navegador = await p.chromium.launch(headless=False)
        contexto = await navegador.new_context(no_viewport=True, locale="es-ES")
        contexto.on("dialog", al_dialogo)
        contexto.on("page", lambda pg: pg.on("download", al_descargar))
        page = await contexto.new_page()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        except Exception as e:
            codigo = re.search(r"net::\w+", str(e))
            print(f"\nLa página inicial no cargó bien "
                  f"({codigo[0] if codigo else type(e).__name__}). "
                  "Puedes escribir la dirección tú en el navegador.")

        print("""
Navega tú en el navegador. En la terminal:
  Enter             guarda la pantalla actual
  una nota + Enter  la guarda con esa nota (p. ej. "sin citas")
  s + Enter         termina
Guarda cada pantalla ANTES de rellenarla y otra vez cuando salga un error o resultado.
CUIDADO: si confirmas la cita en la web, la cita es real.
""")
        leer_terminal(cola, asyncio.get_running_loop())
        while True:
            print(f"[{len(pantallas) + 1:02d}] > ", end="", flush=True)
            nota = await cola.get()
            if nota.lower() == "s":
                break
            abiertas = contexto.pages
            if not abiertas:
                print("  El navegador está cerrado. Fin.")
                break
            page = abiertas[-1]
            if len(abiertas) > 1:
                for i, pg in enumerate(abiertas, 1):
                    print(f"  {i}. {oc.url(pg.url)}")
                print(f"  ¿Qué pestaña? (Enter = {len(abiertas)}) ", end="", flush=True)
                n = await cola.get()
                if n.isdigit() and 1 <= int(n) <= len(abiertas):
                    page = abiertas[int(n) - 1]
            base = carpeta / f"{len(pantallas) + 1:02d}"
            hora = datetime.now().astimezone().isoformat(timespec="seconds")
            try:
                ficha = await asyncio.wait_for(capturar(page, oc, base), ESPERA_S)
            except asyncio.TimeoutError:
                print("  Sin respuesta. ¿Hay un aviso abierto en la web? Ciérralo y repite.")
                continue
            except Exception as e:
                # Sin detalles: el mensaje de Playwright puede citar texto de la página.
                print(f"  No se pudo capturar ({type(e).__name__}). "
                      "Espera a que cargue y repite.")
                continue
            ficha = {"paso": len(pantallas) + 1, "hora": hora, "nota": oc.texto(nota),
                     "avisos_web": oc.todo(dialogos), **ficha}
            dialogos.clear()
            pantallas.append(ficha)
            (carpeta / "recorrido.json").write_text(
                json.dumps(pantallas, ensure_ascii=False, indent=2), encoding="utf-8")
            controles = [c for m in ficha["marcos"] for c in m["controles"] if c["visible"]]
            print(f"  Guardada: {ficha['url']}  ({len(controles)} controles visibles"
                  + (", CAPTCHA" if any(c["visible"] for m in ficha["marcos"]
                                        for c in m["captcha"]) else "") + ")")
            for a in ficha["avisos_script"]:
                print(f"  AVISO: {a}")
        if tareas:
            await asyncio.wait(tareas, timeout=30)
        try:
            await navegador.close()
        except Exception:
            pass
    print(f"\n{len(pantallas)} pantallas en {carpeta}")
    print("Revisa las capturas antes de compartirlas.")


def main() -> None:
    ap = argparse.ArgumentParser(description="Mapeo manual de cita previa de extranjería")
    ap.add_argument("--url", default=URL_INICIAL, help="página inicial")
    args = ap.parse_args()
    try:
        asyncio.run(recorrido(pedir_datos(), args.url))
    except KeyboardInterrupt:
        print("\nInterrumpido. Lo ya capturado sigue en mapeo/.")


if __name__ == "__main__":
    main()
