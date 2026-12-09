import streamlit as st
import pandas as pd
from datetime import timedelta

from operacion_fija import (
    consultar_dia_fijo,
    generar_no_recargar,
    generar_revision_fija,
    hoy_mx,
)
from operacion_bwc import nombre_base

st.set_page_config(page_title="BWC - Recarga día fijo", layout="centered")

st.title("📅 Recarga automática en día fijo")
st.sidebar.caption(f"📄 Google Sheet: **{nombre_base()}**")
st.caption(
    "Flujo nuevo, separado del original. Solo lee BaseOperativa; la única hoja "
    "que escribe es **DiaFijo** (se crea sola si no existe)."
)

st.info(
    "Cada línea se recarga el mismo día del mes de su último movimiento "
    "(recarga, activación o reactivación). Los días 29, 30 y 31 se fuerzan a 28."
)

st.markdown("---")

# === CONSULTA ===
st.header("🔎 Consultar día fijo")
identificador = st.text_input("MSISDN o ICCID", key="fijo_consulta").strip()
if st.button("Consultar"):
    if identificador:
        with st.spinner("Buscando..."):
            info = consultar_dia_fijo(identificador)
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
            archivo, revision, resumen = generar_revision_fija(fecha_revision)
        st.success(
            f"✅ {resumen['lineas']} líneas en la ventana. "
            f"{resumen['nuevos']} quedaron registradas por primera vez en DiaFijo."
        )
        st.dataframe(revision, use_container_width=True)
        with st.expander("🔍 Detalle: por qué entró cada línea"):
            st.caption(
                "Día fijo = día de su última recarga/activación (29-31 → 28). "
                "Las reactivaciones no cambian el día."
            )
            st.dataframe(resumen["detalle"], use_container_width=True)
            st.download_button(
                "⬇️ Descargar detalle (CSV)",
                data=resumen["detalle"].to_csv(index=False).encode("utf-8"),
                file_name=f"detalle_revision_{fecha_revision}.csv",
                mime="text/csv",
            )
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
st.caption("Se genera un día antes: por defecto muestra las recargas de MAÑANA para quitarlas a tiempo.")
fecha_nr = st.date_input("Fecha de la recarga a revisar", value=hoy_mx() + timedelta(days=1), key="fijo_fecha_nr")
if st.button("Generar lista"):
    with st.spinner("Buscando no procede y canceladas..."):
        nombre_archivo, salida, archivo = generar_no_recargar(fecha_nr)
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
