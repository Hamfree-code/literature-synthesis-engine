"""Ocultación de datos personales en mapear_citaprevia (sin navegador ni red)."""
from __future__ import annotations

import pytest

from mapear_citaprevia import OCULTO, Ocultador, limpiar_html


@pytest.fixture
def oc():
    return Ocultador("X1234567L", "José de la Muñoz Li", "+34 612 345 678", "jose.m@example.org")


@pytest.mark.parametrize("texto", [
    "X1234567L", "x-1234567-l", "X 1234567 L", "Y7654321Z", "12345678Z",
    "MUÑOZ LI, JOSE", "MUNOZ", "jose de la munoz li", "Jose\u0301", r"Mu\u00f1oz", "Mu%C3%B1oz",
    "612345678", "612 34 56 78", "+34612345678", "0034 612-345-678",
    "JOSE.M@EXAMPLE.ORG", "jose.m%40example.org",
])
def test_oculta_variantes(oc, texto):
    limpio = oc.texto(f"a {texto} b")
    assert OCULTO in limpio
    assert not any(ch.isdigit() for ch in limpio)
    assert not oc.contiene(limpio)
    assert limpio.startswith("a ") and limpio.endswith(" b")


@pytest.mark.parametrize("texto", [
    "Oficina de la Policía", "Libre", "060", "En este momento no hay citas disponibles.",
    "9612345678123",
])
def test_no_toca_textos_de_la_web(oc, texto):
    assert oc.texto(texto) == texto


def test_html(oc):
    html = ('<!DOCTYPE html><ul><li id="uno">Li &amp; más</li></ul>'
            '<input type="text" name="txtIeg" value="otro"><input name="t" type="hidden" value="tok">'
            '<input type="submit" value="Aceptar"><textarea>algo</textarea>'
            '<a href="/x;jsessionid=ABC123?n=X1234567L" title="José">v</a>'
            '<select name="txtPaisNac"><option selected value="1">PERÚ</option></select>'
            '<!-- Muñoz --><script>if (a < b && c) n="Muñoz";</script>')
    r = limpiar_html(html, oc)
    for dato in ("José", "Muñoz", "X1234567L", "ABC123", "otro", "tok", "algo", "selected"):
        assert dato not in r
    assert '<li id="uno">[OCULTO] &amp; más</li>' in r
    assert 'value="Aceptar"' in r and "a < b && c" in r and "PERÚ" in r


def test_html_con_dato_partido_no_se_guarda(oc):
    assert limpiar_html("<p><b>X</b>1234567<i>L</i></p>", oc) is None
