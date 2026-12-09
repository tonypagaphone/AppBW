# -*- coding: utf-8 -*-
"""Flujo paralelo: recargas automáticas en día fijo del mes.

Este módulo NO modifica el flujo original (operacion_bwc.py / app.py).
Solo LEE las hojas de BaseOperativa y la única hoja en la que ESCRIBE es
"DiaFijo" (se crea sola si no existe).

Reglas:
- El día fijo de cada línea va de 1 a 28 (29, 30 y 31 se fuerzan a 28).
- Día fijo = día del mes de su último movimiento (recarga, activación o
  reactivación). Ej.: recargada el 24-nov -> se recarga el 24 de cada mes.
  Se guarda en DiaFijo cuando la línea entra por primera vez en una revisión.
- El día fijo NUNCA cambia: si una línea se cancela/no procede y luego se
  reactiva (ej. el día 5), vuelve a su día fijo (ej. el 28 siguiente).
  La reactivación queda registrada en la hoja Reactivaciones (flujo original)
  para cobrarla.
- "No procede": la línea queda fuera de las revisiones hasta que se reactive.
- Canceladas: fuera de las revisiones mientras la cancelación sea posterior a
  su última reactivación; aparecen cada mes en el reporte de "no recargar".
"""

from datetime import datetime, timedelta
import io

import gspread
import pandas as pd
import pytz
from gspread_dataframe import get_as_dataframe
from unidecode import unidecode

from operacion_bwc import cargar_base_operativa, guardar_df, convertir_a_excel

HOJA_DIA_FIJO = "DiaFijo"
COLUMNAS_DIA_FIJO = ["msisdn", "iccid", "diaRecarga", "origen", "fechaAsignacion", "ultimaRevision"]

DIA_MAXIMO = 28
DIAS_MINIMOS_ENTRE_RECARGAS = 20
DIAS_MAXIMOS_PRIMERA_RECARGA = 40

ZONA_MX = pytz.timezone("America/Mexico_City")

# Misma matriz que el flujo original: qué días de facturación entran según la
# posición del día dentro de la ventana de 11 días.
BILLING_DAY_INCLUSIONS = {
    0: ["LUNES"],
    1: ["LUNES", "MARTES"],
    2: ["LUNES", "MARTES", "MIERCOLES"],
    3: ["LUNES", "MARTES", "MIERCOLES", "JUEVES"],
    4: ["LUNES", "MARTES", "MIERCOLES", "JUEVES", "VIERNES"],
    5: ["LUNES", "MARTES", "MIERCOLES", "JUEVES", "VIERNES"],
    6: ["LUNES", "MARTES", "MIERCOLES", "JUEVES", "VIERNES"],
    7: ["MARTES", "MIERCOLES", "JUEVES", "VIERNES"],
    8: ["MIERCOLES", "JUEVES", "VIERNES"],
    9: ["JUEVES", "VIERNES"],
    10: ["VIERNES"],
}

COLUMNAS_REVISION = [
    "nombre", "msisdn", "iccid",
    "fechaActivacion", "fechaRenovacionServicio",
    "fechaFacturacion", "codigoDistribuidora",
]

COLUMNAS_NO_RECARGAR = ["icc_id", "msisdn", "nombre", "codigoDistribuidora", "motivo"]

# Prioridad cuando dos movimientos caen el mismo día (gana el mayor).
PRIORIDAD_ORIGEN = {"activacion": 0, "recarga": 1, "reactivacion": 2}


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

def hoy_mx():
    return datetime.now(ZONA_MX).date()


def dia_fijo_de(fecha):
    """Día del mes para recargar (29, 30 y 31 se fuerzan a 28)."""
    return min(pd.Timestamp(fecha).day, DIA_MAXIMO)


def _norm(serie):
    """Identificador limpio: sin apóstrofe, sin espacios, sin '.0' ni 'nan'."""
    s = serie.astype("string").fillna("").str.replace("'", "", regex=False).str.strip()
    s = s.str.replace(r"\.0$", "", regex=True)
    return s.mask(s.str.lower().isin(["nan", "none", "<na>"]), "").astype(object)


def _fecha_txt(fecha):
    if fecha is None or pd.isna(fecha):
        return ""
    fecha = pd.Timestamp(fecha)
    return "sin fecha" if fecha.year == 1900 else str(fecha.date())


def _norm_valor(valor):
    return _norm(pd.Series([valor])).iloc[0]


def _a_fecha(serie):
    """Convierte una columna de texto a fecha (Timestamp a medianoche)."""
    s = serie.astype("string").fillna("").str.replace("'", "", regex=False).str.strip()
    s = s.mask(s.str.lower().isin(["", "nan", "nat", "none", "<na>"]))
    try:
        r = pd.to_datetime(s, errors="coerce", format="mixed")
    except (TypeError, ValueError):
        r = pd.to_datetime(s, errors="coerce")
    return r.dt.normalize()


def _col(df, nombre):
    if nombre in df.columns:
        return df[nombre]
    return pd.Series([None] * len(df), index=df.index, dtype=object)


def _limpiar_hoja(df):
    """Quita columnas 'Unnamed' y renglones vacíos que trae get_as_dataframe."""
    if df is None:
        return pd.DataFrame()
    df = df.loc[:, [c for c in df.columns if not str(c).startswith("Unnamed")]]
    return df.dropna(how="all").reset_index(drop=True)


def _max_por_identificador(df, col_fecha, sin_fecha=None):
    """Diccionarios msisdn -> fecha máxima e iccid -> fecha máxima.

    Renglones sin fecha válida se descartan, o se cuentan con `sin_fecha`.
    """
    df = _limpiar_hoja(df)
    if df.empty:
        return {}, {}
    fechas = _a_fecha(df[col_fecha]) if col_fecha in df.columns else pd.Series(pd.NaT, index=df.index)
    t = pd.DataFrame({
        "msisdn": _norm(_col(df, "msisdn")),
        "iccid": _norm(_col(df, "iccid")),
        "fecha": fechas,
    })
    if sin_fecha is not None:
        t["fecha"] = t["fecha"].fillna(pd.Timestamp(sin_fecha))
    t = t.dropna(subset=["fecha"])
    por_msisdn = t[t["msisdn"] != ""].groupby("msisdn")["fecha"].max().to_dict()
    por_iccid = t[t["iccid"] != ""].groupby("iccid")["fecha"].max().to_dict()
    return por_msisdn, por_iccid


def _buscar_max(mapas, msisdn, iccid):
    por_msisdn, por_iccid = mapas
    fechas = [f for f in (por_msisdn.get(msisdn), por_iccid.get(iccid)) if f is not None and pd.notna(f)]
    return max(fechas) if fechas else None


# ---------------------------------------------------------------------------
# Hoja DiaFijo
# ---------------------------------------------------------------------------

def cargar_dia_fijo(spreadsheet):
    """Lee la hoja DiaFijo; si no existe la crea con sus encabezados."""
    try:
        ws = spreadsheet.worksheet(HOJA_DIA_FIJO)
    except gspread.exceptions.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=HOJA_DIA_FIJO, rows=1000, cols=len(COLUMNAS_DIA_FIJO))
        ws.update([COLUMNAS_DIA_FIJO])
        return pd.DataFrame(columns=COLUMNAS_DIA_FIJO)

    df = _limpiar_hoja(get_as_dataframe(ws, dtype=str))
    for c in COLUMNAS_DIA_FIJO:
        if c not in df.columns:
            df[c] = None
    df = df[COLUMNAS_DIA_FIJO].copy()
    df["msisdn"] = _norm(df["msisdn"])
    df["iccid"] = _norm(df["iccid"])
    return df


def _indice_dia_fijo(dia_fijo_df):
    """iccid -> posición y msisdn -> posición (gana el último renglón)."""
    por_iccid, por_msisdn = {}, {}
    for pos, (m, i) in enumerate(zip(dia_fijo_df["msisdn"], dia_fijo_df["iccid"])):
        if i:
            por_iccid[i] = pos
        if m:
            por_msisdn[m] = pos
    return por_iccid, por_msisdn


def _buscar_dia_fijo(indice, msisdn, iccid):
    por_iccid, por_msisdn = indice
    if iccid and iccid in por_iccid:
        return por_iccid[iccid]
    if msisdn and msisdn in por_msisdn:
        return por_msisdn[msisdn]
    return None


# ---------------------------------------------------------------------------
# Estado de cada línea
# ---------------------------------------------------------------------------

def _eventos(df, col_fecha, origen):
    df = _limpiar_hoja(df)
    if df.empty or col_fecha not in df.columns:
        return pd.DataFrame()
    return pd.DataFrame({
        "msisdn": _norm(_col(df, "msisdn")),
        "iccid": _norm(_col(df, "iccid")),
        "msisdn_raw": _col(df, "msisdn"),
        "iccid_raw": _col(df, "iccid"),
        "nombre": _col(df, "nombre"),
        "fechaActivacion": _col(df, "fechaActivacion"),
        "codigoDistribuidora": _norm(_col(df, "codigoDistribuidora")).map(lambda c: c or None),
        "fecha": _a_fecha(df[col_fecha]),
        "origen": origen,
        "prioridad": PRIORIDAD_ORIGEN[origen],
    })


def estado_lineas(data, dia_fijo_df):
    """Una fila por línea con su último movimiento, día fijo y estado."""

    eventos = pd.concat([
        _eventos(data["activations"], "fechaActivacion", "activacion"),
        _eventos(data["renewals"], "fechaRenovacionServicio", "recarga"),
        _eventos(data["si_procede_base"], "fechaRenovacionServicio", "recarga"),
        _eventos(data["reactivaciones_df"], "fechaRenovacionServicio", "reactivacion"),
    ], ignore_index=True)

    if eventos.empty:
        return pd.DataFrame()

    eventos = eventos.dropna(subset=["fecha"])
    eventos = eventos[(eventos["msisdn"] != "") | (eventos["iccid"] != "")]

    # Llave de la línea: iccid; si falta, el iccid conocido para ese msisdn.
    msisdn_a_iccid = (
        eventos[(eventos["msisdn"] != "") & (eventos["iccid"] != "")]
        .sort_values("fecha")
        .drop_duplicates("msisdn", keep="last")
        .set_index("msisdn")["iccid"].to_dict()
    )
    eventos["llave"] = [
        i if i else (msisdn_a_iccid.get(m) or "M:" + m)
        for m, i in zip(eventos["msisdn"], eventos["iccid"])
    ]

    # La app registra cada reactivación también en Renewals con la misma fecha:
    # ese renglón es la reactivación, no una recarga del ciclo.
    es_react = eventos["origen"] == "reactivacion"
    llaves_react = set(zip(eventos.loc[es_react, "llave"], eventos.loc[es_react, "fecha"]))
    duplicado = [(o == "recarga" and (k, f) in llaves_react)
                 for o, k, f in zip(eventos["origen"], eventos["llave"], eventos["fecha"])]
    eventos = eventos[~pd.Series(duplicado, index=eventos.index)]

    eventos = eventos.sort_values(["fecha", "prioridad"], kind="stable")
    ultimos = eventos.groupby("llave", sort=False).tail(1).set_index("llave")
    # Última recarga/activación (sin contar reactivaciones): de aquí sale el día fijo.
    recargas = eventos[eventos["origen"] != "reactivacion"]
    ult_rec = recargas.groupby("llave", sort=False).tail(1).set_index("llave")
    # Datos descriptivos: el último valor no vacío de cada columna.
    datos = eventos.groupby("llave", sort=False)[["nombre", "fechaActivacion", "codigoDistribuidora"]].last()

    lineas = pd.DataFrame({
        "msisdn": ultimos["msisdn"],
        "iccid": ultimos["iccid"],
        "msisdn_raw": ultimos["msisdn_raw"],
        "iccid_raw": ultimos["iccid_raw"],
        "ultimaFecha": ultimos["fecha"],
        "ultimoOrigen": ultimos["origen"],
    })
    lineas["ultimaRecarga"] = ult_rec["fecha"].reindex(lineas.index)
    lineas["origenRecarga"] = ult_rec["origen"].reindex(lineas.index)
    sin_recarga = lineas["ultimaRecarga"].isna()
    lineas.loc[sin_recarga, "ultimaRecarga"] = lineas.loc[sin_recarga, "ultimaFecha"]
    lineas.loc[sin_recarga, "origenRecarga"] = lineas.loc[sin_recarga, "ultimoOrigen"]
    lineas = lineas.join(datos)

    # Día de facturación de la distribuidora
    day_df = _limpiar_hoja(data["billing_days"])
    if not day_df.empty:
        mapa_dia = dict(zip(
            _norm(day_df["codigoDistribuidora"]),
            day_df["diaFacturacion"].astype("string").fillna("").str.strip().str.upper(),
        ))
    else:
        mapa_dia = {}
    lineas["diaFacturacion"] = lineas["codigoDistribuidora"].map(lambda c: mapa_dia.get(c) if c else None)

    # Estado: canceladas, no procede y última reactivación
    # Una cancelación sin fecha legible cuenta como cancelada (como en el flujo
    # original), salvo que haya una reactivación registrada.
    mapa_cancel = _max_por_identificador(data["cancelations"], "fechaCancelacion", sin_fecha="1900-01-01")
    mapa_np = _max_por_identificador(data["no_procede_base"], "fechaRenovacionServicio")
    mapa_react = _max_por_identificador(data["reactivaciones_df"], "fechaRenovacionServicio")

    fechas_cancel, fechas_np, fechas_react = [], [], []
    for m, i in zip(lineas["msisdn"], lineas["iccid"]):
        fechas_cancel.append(_buscar_max(mapa_cancel, m, i))
        fechas_np.append(_buscar_max(mapa_np, m, i))
        fechas_react.append(_buscar_max(mapa_react, m, i))
    lineas["fechaCancelacion"] = pd.to_datetime(pd.Series(fechas_cancel, index=lineas.index, dtype=object))
    lineas["fechaNoProcede"] = pd.to_datetime(pd.Series(fechas_np, index=lineas.index, dtype=object))
    lineas["fechaReactivacion"] = pd.to_datetime(pd.Series(fechas_react, index=lineas.index, dtype=object))

    reactivada_despues = lineas["fechaReactivacion"].notna() & (
        lineas["fechaReactivacion"] >= lineas["fechaCancelacion"]
    )
    lineas["cancelada"] = lineas["fechaCancelacion"].notna() & ~reactivada_despues
    # No procede: su ciclo es posterior a la última recarga y no hubo una
    # reactivación para ese ciclo (desde ~1 mes antes del ciclo en adelante).
    reactivada_ciclo = lineas["fechaReactivacion"].notna() & (
        lineas["fechaReactivacion"] > lineas["fechaNoProcede"] - timedelta(days=DIA_MAXIMO)
    )
    lineas["noProcede"] = (
        lineas["fechaNoProcede"].notna()
        & (lineas["fechaNoProcede"] >= lineas["ultimaRecarga"])
        & ~reactivada_ciclo
    )

    # Día fijo
    indice = _indice_dia_fijo(dia_fijo_df)
    dias, origenes, fechas_asig, ult_rev, posiciones, nuevos = [], [], [], [], [], []
    for m, i, fecha, origen in zip(lineas["msisdn"], lineas["iccid"], lineas["ultimaRecarga"], lineas["origenRecarga"]):
        pos = _buscar_dia_fijo(indice, m, i)
        guardado = dia_fijo_df.iloc[pos] if pos is not None else None
        asig_guardada = _a_fecha(pd.Series([guardado["fechaAsignacion"]])).iloc[0] if guardado is not None else pd.NaT
        rev_guardada = _a_fecha(pd.Series([guardado["ultimaRevision"]])).iloc[0] if guardado is not None else pd.NaT

        # El día fijo no cambia nunca (ni con cancelación + reactivación).
        tiene_guardado = guardado is not None and pd.notna(pd.to_numeric(guardado["diaRecarga"], errors="coerce"))
        if tiene_guardado:
            dias.append(int(pd.to_numeric(guardado["diaRecarga"])))
            origenes.append(guardado["origen"])
            fechas_asig.append(asig_guardada)
            nuevos.append(False)
        else:
            # Sin día fijo: el día del mes de su última recarga/activación
            # (solo si nunca tuvo una, el de su reactivación).
            dias.append(dia_fijo_de(fecha))
            origenes.append(origen)
            fechas_asig.append(fecha)
            nuevos.append(True)
        ult_rev.append(rev_guardada)
        posiciones.append(pos)

    lineas["diaRecarga"] = pd.Series(dias, index=lineas.index, dtype=object)
    lineas["origenDia"] = origenes
    lineas["fechaAsignacion"] = pd.to_datetime(pd.Series(fechas_asig, index=lineas.index, dtype=object))
    lineas["ultimaRevision"] = pd.to_datetime(pd.Series(ult_rev, index=lineas.index, dtype=object))
    lineas["posDiaFijo"] = pd.Series(posiciones, index=lineas.index, dtype=object)
    lineas["diaNuevo"] = nuevos
    return lineas.reset_index(drop=True)


def _proxima_fecha(dia_recarga, despues_de):
    """Primera fecha con ese día del mes al menos DIAS_MINIMOS después de `despues_de`."""
    base = pd.Timestamp(despues_de).normalize()
    for meses in range(0, 3):
        mes = base + pd.DateOffset(months=meses)
        candidata = pd.Timestamp(year=mes.year, month=mes.month, day=int(dia_recarga))
        if (candidata - base).days >= DIAS_MINIMOS_ENTRE_RECARGAS:
            return candidata
    return None


# ---------------------------------------------------------------------------
# 1. Revisión con día fijo
# ---------------------------------------------------------------------------

def _seleccionar_revision(lineas, first_day):
    """Devuelve (DataFrame revisión, lista de asignaciones para DiaFijo)."""
    first_day = pd.Timestamp(first_day).normalize()
    ventana = [first_day + timedelta(days=i) for i in range(11)]
    lunes_anterior = first_day - timedelta(days=7)
    dias_a_fechas = {
        "LUNES": lunes_anterior,
        "MARTES": lunes_anterior + timedelta(days=1),
        "MIERCOLES": lunes_anterior + timedelta(days=2),
        "JUEVES": lunes_anterior + timedelta(days=3),
        "VIERNES": lunes_anterior + timedelta(days=4),
    }

    filas, asignaciones, detalle = [], [], []
    if lineas.empty:
        return pd.DataFrame(columns=COLUMNAS_REVISION), asignaciones, pd.DataFrame()

    activas = lineas[~lineas["cancelada"] & ~lineas["noProcede"]]
    for _, l in activas.iterrows():
        for i, dia in enumerate(ventana):
            if l["diaFacturacion"] not in BILLING_DAY_INCLUSIONS[i]:
                continue

            if dia.day != int(l["diaRecarga"]):
                continue
            # Después de su último movimiento (si se reactivó ese mismo día, ya
            # quedó recargada: le toca el mes siguiente).
            if dia <= l["ultimaFecha"]:
                continue
            # Al menos ~20 días desde su última recarga del ciclo. Una
            # reactivación NO mueve la fecha: vuelve a su día fijo.
            if (dia - l["ultimaRecarga"]).days < DIAS_MINIMOS_ENTRE_RECARGAS:
                continue
            # Sin día fijo guardado: solo la recarga inmediata siguiente a su
            # último movimiento (evita revivir líneas con historial viejo).
            if l["diaNuevo"] and (dia - l["ultimaFecha"]).days > DIAS_MAXIMOS_PRIMERA_RECARGA:
                continue
            rev = l["ultimaRevision"]
            if pd.notna(rev) and rev != dia and (dia - rev).days < DIAS_MINIMOS_ENTRE_RECARGAS:
                continue
            dia_asignado = int(l["diaRecarga"])
            origen = l["origenDia"]
            fecha_asig = l["fechaAsignacion"]

            filas.append({
                "nombre": unidecode(str(l["nombre"])) if pd.notna(l["nombre"]) else "",
                "msisdn": l["msisdn_raw"],
                "iccid": l["iccid_raw"],
                "fechaActivacion": l["fechaActivacion"],
                "fechaRenovacionServicio": dia.date(),
                "fechaFacturacion": dias_a_fechas[l["diaFacturacion"]].date(),
                "codigoDistribuidora": l["codigoDistribuidora"],
            })
            detalle.append({
                "msisdn": l["msisdn"],
                "nombre": l["nombre"],
                "fechaRenovacionServicio": dia.date(),
                "diaFijo": dia_asignado,
                "diaFijoYaGuardado": "no" if l["diaNuevo"] else "si",
                "ultimaRecarga": _fecha_txt(l["ultimaRecarga"]),
                "tipoUltimaRecarga": l["origenRecarga"],
                "reactivacion": _fecha_txt(l["fechaReactivacion"]),
                "cancelacion": _fecha_txt(l["fechaCancelacion"]),
                "noProcede": _fecha_txt(l["fechaNoProcede"]),
                "diaFacturacion": l["diaFacturacion"],
            })
            asignaciones.append({
                "pos": l["posDiaFijo"],
                "msisdn": l["msisdn"],
                "iccid": l["iccid"],
                "diaRecarga": dia_asignado,
                "origen": origen,
                "fechaAsignacion": fecha_asig,
                "ultimaRevision": dia,
            })
            break

    revision = pd.DataFrame(filas, columns=COLUMNAS_REVISION)
    detalle = pd.DataFrame(detalle)
    if not revision.empty:
        revision = revision.drop_duplicates(subset=["msisdn"], keep="last")
        detalle = detalle.drop_duplicates(subset=["msisdn"], keep="last")
    return revision, asignaciones, detalle


def _aplicar_asignaciones(dia_fijo_df, asignaciones):
    """Inserta/actualiza DiaFijo. Devuelve (df, hubo_cambios)."""
    df = dia_fijo_df.copy()
    cambios = False
    nuevos = []
    for a in asignaciones:
        valores = {
            "msisdn": a["msisdn"],
            "iccid": a["iccid"],
            "diaRecarga": str(a["diaRecarga"]),
            "origen": a["origen"],
            "fechaAsignacion": pd.Timestamp(a["fechaAsignacion"]).strftime("%Y-%m-%d"),
            "ultimaRevision": pd.Timestamp(a["ultimaRevision"]).strftime("%Y-%m-%d"),
        }
        if a["pos"] is None or pd.isna(a["pos"]):
            nuevos.append(valores)
            cambios = True
            continue
        pos = int(a["pos"])
        actual = df.iloc[pos]
        if any(str(actual[c]) != valores[c] for c in COLUMNAS_DIA_FIJO):
            for c in COLUMNAS_DIA_FIJO:
                df.iat[pos, df.columns.get_loc(c)] = valores[c]
            cambios = True
    if nuevos:
        df = pd.concat([df, pd.DataFrame(nuevos, columns=COLUMNAS_DIA_FIJO)], ignore_index=True)
    return df, cambios


def generar_revision_fija(first_renewal_day):
    """Genera el Excel de revisión (mismas columnas que el flujo original).

    Solo escribe en la hoja DiaFijo.
    """
    data = cargar_base_operativa()
    spreadsheet = data["spreadsheet"]
    dia_fijo_df = cargar_dia_fijo(spreadsheet)

    lineas = estado_lineas(data, dia_fijo_df)
    revision, asignaciones, detalle = _seleccionar_revision(lineas, first_renewal_day)

    dia_fijo_actualizado, cambios = _aplicar_asignaciones(dia_fijo_df, asignaciones)
    if cambios:
        guardar_df(HOJA_DIA_FIJO, dia_fijo_actualizado, spreadsheet)

    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="xlsxwriter") as writer:
        revision.to_excel(writer, index=False, sheet_name="Revision")
    buffer.seek(0)

    resumen = {
        "lineas": len(revision),
        "nuevos": sum(1 for a in asignaciones if a["pos"] is None or pd.isna(a["pos"])),
        "detalle": detalle,
    }
    return buffer, revision, resumen


# ---------------------------------------------------------------------------
# 2. Reporte diario: líneas que NO se recargan
# ---------------------------------------------------------------------------

def _seleccionar_no_recargar(data, lineas, fecha):
    fecha = pd.Timestamp(fecha).normalize()
    filas = []

    # Canceladas: cada mes, en su día fijo.
    if not lineas.empty:
        canceladas = lineas[lineas["cancelada"] & (lineas["fechaCancelacion"] <= fecha)]
        for _, l in canceladas.iterrows():
            if int(l["diaRecarga"]) == fecha.day:
                filas.append({
                    "icc_id": l["iccid"],
                    "msisdn": l["msisdn"],
                    "nombre": l["nombre"],
                    "codigoDistribuidora": l["codigoDistribuidora"],
                    "motivo": "Cancelada",
                })

    # No procede: solo en la fecha de su ciclo (salvo que ya se haya
    # reactivado para ese ciclo).
    mapa_react = _max_por_identificador(data["reactivaciones_df"], "fechaRenovacionServicio")
    np_df = _limpiar_hoja(data["no_procede_base"])
    if not np_df.empty and "fechaRenovacionServicio" in np_df.columns:
        np_df = np_df[_a_fecha(np_df["fechaRenovacionServicio"]) == fecha]
        for m, i, n, c in zip(_norm(_col(np_df, "msisdn")), _norm(_col(np_df, "iccid")),
                              _col(np_df, "nombre"), _norm(_col(np_df, "codigoDistribuidora"))):
            react = _buscar_max(mapa_react, m, i)
            if react is not None and react > fecha - timedelta(days=DIA_MAXIMO):
                continue
            filas.append({
                "icc_id": i, "msisdn": m, "nombre": n,
                "codigoDistribuidora": c, "motivo": "No procede",
            })

    salida = pd.DataFrame(filas, columns=COLUMNAS_NO_RECARGAR)
    if not salida.empty:
        # Si una línea está en ambos casos, gana "Cancelada" (va primero).
        salida = salida.drop_duplicates(subset=["msisdn"], keep="first")
        salida = salida.drop_duplicates(subset=["icc_id"], keep="first")
        salida = salida.reset_index(drop=True)
    return salida


def generar_no_recargar(fecha=None):
    """Líneas que NO deben recargarse en `fecha` (por defecto, mañana).

    Solo lectura: no modifica ninguna hoja.
    """
    if fecha is None:
        fecha = hoy_mx() + timedelta(days=1)
    data = cargar_base_operativa()
    dia_fijo_df = cargar_dia_fijo(data["spreadsheet"])
    lineas = estado_lineas(data, dia_fijo_df)
    salida = _seleccionar_no_recargar(data, lineas, fecha)
    nombre_archivo = f"No_recargar_{pd.Timestamp(fecha).date()}.xlsx"
    return nombre_archivo, salida, convertir_a_excel(salida)


# ---------------------------------------------------------------------------
# 3. Consulta
# ---------------------------------------------------------------------------

def _describir(l):
    if l["cancelada"]:
        estado = f"Cancelada (desde {_fecha_txt(l['fechaCancelacion'])})"
    elif l["noProcede"]:
        estado = f"No procede (ciclo {l['fechaNoProcede'].date()})"
    else:
        estado = "Activa"

    dia = f"{int(l['diaRecarga'])} de cada mes"
    if l["diaNuevo"]:
        dia += " (se guardará en la próxima revisión)"
    proxima = _proxima_fecha(l["diaRecarga"], l["ultimaRecarga"])
    while proxima is not None and proxima <= l["ultimaFecha"]:
        proxima = proxima + pd.DateOffset(months=1)

    return {
        "nombre": l["nombre"],
        "msisdn": l["msisdn"],
        "iccid": l["iccid"],
        "codigoDistribuidora": l["codigoDistribuidora"],
        "diaFacturacion": l["diaFacturacion"],
        "diaRecarga": dia,
        "proximaRecarga": str(proxima.date()) if proxima is not None else "",
        "origenDia": l["origenDia"],
        "ultimaRecarga": f"{l['origenRecarga']} {l['ultimaRecarga'].date()}",
        "ultimaReactivacion": _fecha_txt(l["fechaReactivacion"]),
        "ultimaCancelacion": _fecha_txt(l["fechaCancelacion"]),
        "ultimoNoProcede": _fecha_txt(l["fechaNoProcede"]),
        "estado": estado,
    }


def consultar_dia_fijo(identificador):
    ident = _norm_valor(identificador)
    if not ident:
        return None
    data = cargar_base_operativa()
    dia_fijo_df = cargar_dia_fijo(data["spreadsheet"])
    lineas = estado_lineas(data, dia_fijo_df)
    if lineas.empty:
        return None
    encontradas = lineas[(lineas["msisdn"] == ident) | (lineas["iccid"] == ident)]
    if encontradas.empty:
        return None
    return _describir(encontradas.iloc[-1])
