import streamlit as st
import pandas as pd
from datetime import timedelta

from operacion_fija import (
    consultar_dia_fijo,
    generar_revision_fija,
    hoy_mx,
    procesar_recargas_dia_fijo,
)
from operacion_bwc import nombre_base

st.set_page_config(page_title="BWC - Recarga día fijo", layout="centered")

st.title("📅 Recarga automática en día fijo")
st.sidebar.caption(f"📄 Google Sheet: **{nombre_base()}**")
st.info(
    "Cada línea se recarga el día del mes que diga la hoja **DiaFijo** "
    "(columnas `msisdn`, `iccid`, `diaRecarga`; días 29-31 cuentan como 28). "
    "Las líneas que no estén en DiaFijo no entran a la revisión."
)


def _mostrar_tabla(titulo, df, archivo, tipo="warning"):
    if df is None or df.empty:
        return
    getattr(st, tipo)(f"{titulo}: {len(df)}")
    with st.expander(f"Ver {titulo.lower()}"):
        st.dataframe(df, use_container_width=True)
        st.download_button(f"⬇️ Descargar ({len(df)})", data=df.to_csv(index=False).encode("utf-8"),
                           file_name=archivo, mime="text/csv", key=archivo)


st.markdown("---")

# === CONSULTA ===
st.header("🔎 Consultar línea")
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
            archivo, revision, avisos = generar_revision_fija(fecha_revision)
        st.success(f"✅ {len(revision)} líneas en la revisión.")
        st.dataframe(revision, use_container_width=True)
        st.download_button(
            label="📄 Descargar revisión (Excel)",
            data=archivo,
            file_name=f"revision_dia_fijo_{fecha_revision}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        _mostrar_tabla("Quitadas por cancelación o no procede", avisos["quitadas"],
                       f"quitadas_{fecha_revision}.csv", tipo="info")
        _mostrar_tabla("Renglones de DiaFijo con problema", avisos["problemas_dia_fijo"],
                       f"problemas_dia_fijo_{fecha_revision}.csv")
        _mostrar_tabla("Líneas con movimiento reciente que NO están en DiaFijo", avisos["sin_dia_fijo"],
                       f"sin_dia_fijo_{fecha_revision}.csv")
    else:
        st.warning("⚠️ Selecciona una fecha válida.")

st.markdown("---")

# === RECARGAS DEL DÍA ===
st.header("⚡ Procesar recargas del día")
st.caption(
    "Igual que antes: pasa las de ese día de Next Renewals a Renewals. "
    "El archivo trae además las que NO se deben recargar ese día (no procede o cancelada)."
)
fecha_dia = st.date_input("Día de recarga", value=hoy_mx() + timedelta(days=1), key="fijo_fecha_dia")
if st.button("Procesar recargas"):
    with st.spinner("Procesando..."):
        nombre_archivo, salida, archivo = procesar_recargas_dia_fijo(fecha_dia)
    si = int((salida["recargar"] == "SI").sum())
    no = int((salida["recargar"] == "NO").sum())
    st.success(f"✅ {si} se recargan y {no} NO se deben recargar el {fecha_dia}.")
    st.dataframe(salida, use_container_width=True)
    st.download_button(
        label="⬇️ Descargar archivo de recargas",
        data=archivo,
        file_name=nombre_archivo,
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
