import streamlit as st
import pandas as pd
from datetime import timedelta

from operacion_fija import (
    FECHA_INICIO,
    consultar_dia_fijo,
    generar_no_recargar,
    generar_revision_fija,
    hoy_mx,
)

st.set_page_config(page_title="BWC - Recarga día fijo", layout="centered")

st.title("📅 Recarga automática en día fijo")
st.caption(
    "Flujo nuevo, separado del original. Solo lee BaseOperativa; la única hoja "
    "que escribe es **DiaFijo** (se crea sola si no existe)."
)

with st.expander("⚙️ Configuración"):
    fecha_inicio = st.date_input(
        "Inicio del esquema de día fijo",
        value=FECHA_INICIO,
        help=(
            "Activaciones y reactivaciones a partir de esta fecha toman su propio día "
            "como día fijo. Las líneas anteriores sin día fijo usan una última vez la "
            "regla de +29 días y ese día queda fijo. Los días 29, 30 y 31 se fuerzan a 28."
        ),
    )

st.markdown("---")

# === CONSULTA ===
st.header("🔎 Consultar día fijo")
identificador = st.text_input("MSISDN o ICCID", key="fijo_consulta").strip()
if st.button("Consultar"):
    if identificador:
        with st.spinner("Buscando..."):
            info = consultar_dia_fijo(identificador, fecha_inicio)
        if info:
            st.table(pd.DataFrame(info.items(), columns=["Campo", "Valor"]).set_index("Campo"))
        else:
            st.info("No se encontró la línea.")
    else:
        st.warning("Ingresa un identificador.")

st.markdown("---")

# === REVISIÓN ===
st.header("📥 Archivo de revisión (día fijo)")
fecha_revision = st.date_input(
    "Primer día del ciclo de renovación (usualmente lunes)",
    value=st.session_state.get("fijo_fecha_revision", None),
    key="fijo_fecha_revision_input",
)
if st.button("Generar revisión"):
    if fecha_revision:
        st.session_state.fijo_fecha_revision = fecha_revision
        with st.spinner("Generando archivo..."):
            archivo, revision, resumen = generar_revision_fija(fecha_revision, fecha_inicio)
        st.success(
            f"✅ {resumen['lineas']} líneas en la ventana. "
            f"{resumen['transicion']} quedaron con día fijo nuevo (transición)."
        )
        st.dataframe(revision, use_container_width=True)
        st.download_button(
            label="📄 Descargar revisión (Excel)",
            data=archivo,
            file_name=f"revision_dia_fijo_{fecha_revision}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    else:
        st.warning("⚠️ Selecciona una fecha válida.")

st.markdown("---")

# === NO RECARGAR ===
st.header("🚫 Líneas que NO se deben recargar")
fecha_nr = st.date_input("Fecha de recarga", value=hoy_mx() + timedelta(days=1), key="fijo_fecha_nr")
if st.button("Generar lista"):
    with st.spinner("Buscando no procede y canceladas..."):
        nombre_archivo, salida, archivo = generar_no_recargar(fecha_nr, fecha_inicio)
    if salida.empty:
        st.success("No hay líneas para quitar de la recarga en esa fecha.")
    else:
        st.warning(f"{len(salida)} líneas NO deben recargarse el {fecha_nr}.")
        st.dataframe(salida, use_container_width=True)
    st.download_button(
        label="⬇️ Descargar lista (Excel)",
        data=archivo,
        file_name=nombre_archivo,
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
