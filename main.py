from flask import Flask, render_template, send_from_directory, redirect, Response, request, jsonify
from datetime import datetime
import os, json
import smtplib
from email.mime.text import MIMEText
import requests

app = Flask(__name__)

# ── CORS para el panel de administración de retiros ───────
# El panel-retiros.htm se abre como archivo local (file://) en la
# computadora del administrador, así que el navegador necesita estas
# cabeceras para permitir el fetch hacia este dominio. Solo se aplica
# a las rutas de gestión de retiros, protegidas además por la clave
# RECOVERY_SECRET_KEY en el header X-Recovery-Key.
RETIROS_ADMIN_PREFIX = "/api/casino/retiros"

@app.after_request
def add_cors_headers(response):
    if request.path.startswith(RETIROS_ADMIN_PREFIX):
        response.headers["Access-Control-Allow-Origin"]  = "*"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Recovery-Key"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return response

@app.route(f"{RETIROS_ADMIN_PREFIX}", methods=["OPTIONS"])
@app.route(f"{RETIROS_ADMIN_PREFIX}/<path:_subpath>", methods=["OPTIONS"])
def retiros_preflight(_subpath=None):
    # Responde al preflight CORS que el navegador envía antes del
    # GET/POST real cuando hay headers personalizados como X-Recovery-Key.
    return "", 204

# ── MERCADOPAGO ───────────────────────────────────────────
try:
    import mercadopago
    MP_ACCESS_TOKEN = os.environ.get("MP_ACCESS_TOKEN", "")
    sdk = mercadopago.SDK(MP_ACCESS_TOKEN) if MP_ACCESS_TOKEN else None
except ImportError:
    sdk = None

# ── PAYPAL ─────────────────────────────────────────────────
# Se usa la API REST de PayPal directamente (Orders API v2) en vez de
# un SDK, para no agregar otra dependencia. Requiere una app creada en
# https://developer.paypal.com/dashboard/applications con Client ID y
# Secret, y un Webhook apuntando a /api/cursos/paypal-webhook suscrito
# a los eventos CHECKOUT.ORDER.APPROVED y PAYMENT.CAPTURE.COMPLETED.
PAYPAL_CLIENT_ID     = os.environ.get("PAYPAL_CLIENT_ID", "")
PAYPAL_CLIENT_SECRET = os.environ.get("PAYPAL_CLIENT_SECRET", "")
PAYPAL_WEBHOOK_ID    = os.environ.get("PAYPAL_WEBHOOK_ID", "")
# "https://api-m.sandbox.paypal.com" mientras se prueba, luego cambiar
# la variable de entorno a "https://api-m.paypal.com" en producción.
PAYPAL_API_BASE = os.environ.get("PAYPAL_API_BASE", "https://api-m.paypal.com")


def _paypal_token():
    """Pide un access token OAuth2 de PayPal (client credentials)."""
    resp = requests.post(
        f"{PAYPAL_API_BASE}/v1/oauth2/token",
        auth=(PAYPAL_CLIENT_ID, PAYPAL_CLIENT_SECRET),
        data={"grant_type": "client_credentials"},
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json()["access_token"]

# ── FIREBASE / FIRESTORE ──────────────────────────────────
try:
    import firebase_admin
    from firebase_admin import credentials, firestore as fs

    if not firebase_admin._apps:
        cred_json = os.environ.get("FIREBASE_CREDENTIALS")
        if cred_json:
            cred = credentials.Certificate(json.loads(cred_json))
        elif os.path.exists("serviceAccountKey.json"):
            cred = credentials.Certificate("serviceAccountKey.json")
        else:
            cred = None

        if cred:
            firebase_admin.initialize_app(cred)

    db = fs.client() if firebase_admin._apps else None
except Exception as e:
    print(f"Firebase init error: {e}")
    db = None

PRECIO_POR_CREDITO = 1
MONTOS_VALIDOS     = {1000, 2000, 3000, 5000, 10000}

# ── EMAIL (Gmail SMTP) ────────────────────────────────────
EMAIL_REMITENTE = os.environ.get("EMAIL_REMITENTE", "aulaplcsoporte@gmail.com")
EMAIL_PASSWORD  = os.environ.get("EMAIL_APP_PASSWORD", "")

def enviar_correo(destinatario, asunto, cuerpo):
    """Envía un correo simple por Gmail SMTP. No lanza excepción hacia
    arriba: si falla, solo lo registra en logs, para no bloquear la
    acción principal (marcar el retiro como pagado) por un problema
    de correo."""
    if not EMAIL_PASSWORD:
        print("Email no enviado: falta EMAIL_APP_PASSWORD")
        return False

    try:
        msg = MIMEText(cuerpo)
        msg["Subject"] = asunto
        msg["From"]    = EMAIL_REMITENTE
        msg["To"]      = destinatario

        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(EMAIL_REMITENTE, EMAIL_PASSWORD)
            server.sendmail(EMAIL_REMITENTE, [destinatario], msg.as_string())
        return True
    except Exception as e:
        print(f"Error enviando correo a {destinatario}: {e}")
        return False

# ── PÁGINA PRINCIPAL ──────────────────────────────────────
@app.route("/")
def home():
    return redirect("/cursos")

# ── ADS ───────────────────────────────────────────────────
@app.route("/ads.txt")
def ads():
    return send_from_directory("static", "ads.txt")

# ── SECCIONES PRINCIPALES ─────────────────────────────────
@app.route("/cursos")
def cursos():
    return render_template("cursos.html")

@app.route("/cursos/tia-portal")
def tia_portal():
    return render_template("tia-portal.html")

@app.route("/cursos/hmi-scada")
def hmi_scada():
    return render_template("hmi-scada.html")

@app.route("/software")
def software():
    return render_template("software.html")

@app.route("/comunidad")
def comunidad():
    return render_template("comunidad.html")

@app.route("/simulador-plc")
def simulador_plc():
    return render_template("simulador-plc.html")

@app.route("/simulador-vfd")
def simulador_vfd():
    return render_template("simulador-vfd.html")

@app.route("/dudas")
def dudas():
    return render_template("dudas.html")

@app.route("/tienda")
def tienda():
    return render_template("tienda.html")

@app.route("/casino")
def casino():
    return render_template("casino.html")

# ── CASINO: CREAR PREFERENCIA DE PAGO ────────────────────
@app.route("/api/casino/comprar", methods=["POST"])
def casino_comprar():
    if not sdk:
        return jsonify({"error": "Pagos no configurados"}), 503

    data     = request.get_json(silent=True) or {}
    monto    = int(data.get("monto", 0))
    uid      = str(data.get("uid", "")).strip()

    # Bloquear compras sin sesión iniciada
    if not uid or uid == "anonimo":
        return jsonify({"error": "Debes iniciar sesión para comprar créditos"}), 401

    if not db:
        return jsonify({"error": "Servicio no disponible"}), 503

    # Verificar que el uid corresponda a un usuario real registrado
    user_snap = db.collection("usuarios").document(uid).get()
    if not user_snap.exists:
        return jsonify({"error": "Usuario no válido"}), 401

    if monto not in MONTOS_VALIDOS:
        return jsonify({"error": "Monto inválido"}), 400

    creditos = monto * PRECIO_POR_CREDITO

    preference_data = {
        "items": [{
            "title":       f"Ruleta AulaPLC — {creditos:,} créditos",
            "quantity":    1,
            "unit_price":  monto,
            "currency_id": "CLP"
        }],
        "metadata": {
            "uid":      uid,
            "creditos": creditos
        },
        "back_urls": {
            "success": "https://aulaplc.com/casino?mp_status=approved",
            "failure": "https://aulaplc.com/casino?mp_status=failure",
            "pending": "https://aulaplc.com/casino?mp_status=pending"
        },
        "auto_return":      "approved",
        "notification_url": "https://aulaplc.com/api/casino/webhook"
    }

    result = sdk.preference().create(preference_data)

    if result["status"] != 201:
        return jsonify({"error": "Error MercadoPago"}), 500

    return jsonify({"init_point": result["response"]["init_point"]})


# ── CASINO: SOLICITAR RETIRO ───────────────────────────────
RETIRO_MINIMO = 1000

TIPOS_CUENTA_VALIDOS = {"cuenta_rut", "cuenta_corriente", "cuenta_vista", "cuenta_ahorro"}

@app.route("/api/casino/retiro", methods=["POST"])
def casino_retiro():
    if not db:
        return jsonify({"error": "Servicio no disponible"}), 503

    data       = request.get_json(silent=True) or {}
    uid        = str(data.get("uid", "")).strip()
    datos_pago_raw = data.get("datos_pago") or {}

    if not isinstance(datos_pago_raw, dict):
        return jsonify({"error": "Datos de pago inválidos"}), 400

    nombre        = str(datos_pago_raw.get("nombre", "")).strip()
    apellido      = str(datos_pago_raw.get("apellido", "")).strip()
    rut           = str(datos_pago_raw.get("rut", "")).strip()
    banco         = str(datos_pago_raw.get("banco", "")).strip()
    tipo_cuenta   = str(datos_pago_raw.get("tipo_cuenta", "")).strip()
    numero_cuenta = str(datos_pago_raw.get("numero_cuenta", "")).strip()
    correo        = str(datos_pago_raw.get("correo", "")).strip()

    try:
        monto = int(data.get("monto", 0))
    except (TypeError, ValueError):
        return jsonify({"error": "Monto inválido"}), 400

    if not uid or uid == "anonimo":
        return jsonify({"error": "Debes iniciar sesión para retirar"}), 401

    if monto < RETIRO_MINIMO:
        return jsonify({"error": f"El monto mínimo de retiro es {RETIRO_MINIMO}"}), 400

    if not all([nombre, apellido, rut, banco, numero_cuenta, correo]):
        return jsonify({"error": "Debes completar todos los datos de pago"}), 400

    if tipo_cuenta not in TIPOS_CUENTA_VALIDOS:
        return jsonify({"error": "Tipo de cuenta inválido"}), 400

    if "@" not in correo:
        return jsonify({"error": "Correo inválido"}), 400

    datos_pago = {
        "nombre":        nombre,
        "apellido":      apellido,
        "rut":           rut,
        "banco":         banco,
        "tipo_cuenta":   tipo_cuenta,
        "numero_cuenta": numero_cuenta,
        "correo":        correo,
    }

    user_ref = db.collection("usuarios").document(uid)
    user_snap = user_ref.get()
    if not user_snap.exists:
        return jsonify({"error": "Usuario no válido"}), 401

    # Descontar el saldo de forma atómica: falla si no hay saldo suficiente,
    # evitando que el usuario quede con saldo negativo o retire dos veces
    # el mismo crédito con solicitudes simultáneas.
    @fs.transactional
    def descontar(transaction, ref):
        snap     = ref.get(transaction=transaction)
        actuales = (snap.to_dict() or {}).get("casino_credits", 0)
        if actuales < monto:
            raise ValueError("saldo_insuficiente")
        transaction.update(ref, {"casino_credits": actuales - monto})
        return actuales - monto

    try:
        nuevo_saldo = descontar(db.transaction(), user_ref)
    except ValueError:
        return jsonify({"error": "Saldo insuficiente"}), 400
    except Exception as e:
        print(f"Error descontando saldo para retiro: {e}")
        return jsonify({"error": "Error al procesar el retiro"}), 500

    # Crear la solicitud de retiro pendiente de pago manual
    retiro_ref = db.collection("retiros").document()
    retiro_ref.set({
        "uid":         uid,
        "monto":       monto,
        "datos_pago":  datos_pago,
        "estado":      "pendiente",
        "fecha":       datetime.utcnow().isoformat()
    })

    return jsonify({"ok": True, "nuevo_saldo": nuevo_saldo, "retiro_id": retiro_ref.id})


# ── CASINO: GESTIÓN DE RETIROS (admin) ────────────────────
# Endpoints protegidos con RECOVERY_SECRET_KEY (header X-Recovery-Key)
# para que el dueño del sitio liste, apruebe o rechace solicitudes.

@app.route("/api/casino/retiros", methods=["GET"])
def casino_listar_retiros():
    secret = os.environ.get("RECOVERY_SECRET_KEY", "")
    if not secret or request.headers.get("X-Recovery-Key", "") != secret:
        return jsonify({"error": "No autorizado"}), 401
    if not db:
        return jsonify({"error": "Servicio no disponible"}), 503

    estado = request.args.get("estado", "pendiente")
    query  = db.collection("retiros")
    if estado != "todos":
        query = query.where("estado", "==", estado)

    docs = query.stream()
    retiros = []
    for d in docs:
        item = d.to_dict()
        item["id"] = d.id
        retiros.append(item)

    retiros.sort(key=lambda r: r.get("fecha", ""), reverse=True)
    return jsonify({"retiros": retiros})


@app.route("/api/casino/retiros/<retiro_id>/marcar-pagado", methods=["POST"])
def casino_marcar_pagado(retiro_id):
    secret = os.environ.get("RECOVERY_SECRET_KEY", "")
    if not secret or request.headers.get("X-Recovery-Key", "") != secret:
        return jsonify({"error": "No autorizado"}), 401
    if not db:
        return jsonify({"error": "Servicio no disponible"}), 503

    retiro_ref = db.collection("retiros").document(retiro_id)
    snap = retiro_ref.get()
    if not snap.exists:
        return jsonify({"error": "Retiro no encontrado"}), 404
    if snap.to_dict().get("estado") != "pendiente":
        return jsonify({"error": "Este retiro ya fue procesado"}), 400

    retiro_ref.update({
        "estado":      "pagado",
        "fecha_pago":  datetime.utcnow().isoformat()
    })

    # Enviar correo de confirmación al usuario
    retiro = snap.to_dict()
    datos_pago = retiro.get("datos_pago") or {}
    correo_usuario = datos_pago.get("correo", "")
    nombre_usuario = datos_pago.get("nombre", "")
    monto_retiro   = int(retiro.get("monto", 0))
    banco          = datos_pago.get("banco", "")
    tipo_cuenta    = datos_pago.get("tipo_cuenta", "").replace("_", " ").capitalize()
    numero_cuenta  = datos_pago.get("numero_cuenta", "")

    if correo_usuario:
        cuerpo = f"""Hola {nombre_usuario},

Tu solicitud de retiro ha sido procesada exitosamente. ✅

━━━━━━━━━━━━━━━━━━━━━━━━
  Monto transferido: ${monto_retiro:,} CLP
  Banco: {banco}
  Tipo de cuenta: {tipo_cuenta}
  N° cuenta: {numero_cuenta}
━━━━━━━━━━━━━━━━━━━━━━━━

La transferencia fue realizada a los datos bancarios que indicaste en tu solicitud.
Si tienes alguna consulta, puedes escribirnos a aulaplcsoporte@gmail.com.

¡Gracias por usar AulaPLC Casino!

— Equipo AulaPLC
https://aulaplc.com
"""
        enviar_correo(
            correo_usuario,
            f"✅ Pago realizado — ${monto_retiro:,} CLP | AulaPLC Casino",
            cuerpo
        )

    return jsonify({"ok": True})


@app.route("/api/casino/retiros/<retiro_id>/rechazar", methods=["POST"])
def casino_rechazar_retiro(retiro_id):
    secret = os.environ.get("RECOVERY_SECRET_KEY", "")
    if not secret or request.headers.get("X-Recovery-Key", "") != secret:
        return jsonify({"error": "No autorizado"}), 401
    if not db:
        return jsonify({"error": "Servicio no disponible"}), 503

    retiro_ref = db.collection("retiros").document(retiro_id)
    snap = retiro_ref.get()
    if not snap.exists:
        return jsonify({"error": "Retiro no encontrado"}), 404

    retiro = snap.to_dict()
    if retiro.get("estado") != "pendiente":
        return jsonify({"error": "Este retiro ya fue procesado"}), 400

    uid    = retiro.get("uid")
    monto  = int(retiro.get("monto", 0))
    user_ref = db.collection("usuarios").document(uid)

    # Devolver los créditos al usuario de forma atómica
    @fs.transactional
    def devolver(transaction, ref):
        snap_u   = ref.get(transaction=transaction)
        actuales = (snap_u.to_dict() or {}).get("casino_credits", 0)
        transaction.update(ref, {"casino_credits": actuales + monto})

    try:
        devolver(db.transaction(), user_ref)
    except Exception as e:
        print(f"Error devolviendo créditos al rechazar retiro: {e}")
        return jsonify({"error": "Error al devolver créditos"}), 500

    retiro_ref.update({
        "estado":      "rechazado",
        "fecha_pago":  datetime.utcnow().isoformat()
    })

    # Notificar al usuario que su retiro fue rechazado y los créditos devueltos
    datos_pago_r   = retiro.get("datos_pago") or {}
    correo_usuario = datos_pago_r.get("correo", "")
    nombre_usuario = datos_pago_r.get("nombre", "")

    if correo_usuario:
        cuerpo_rechazo = f"""Hola {nombre_usuario},

Tu solicitud de retiro de ${monto:,} CLP no pudo ser procesada en esta oportunidad. ❌

Los créditos han sido devueltos automáticamente a tu cuenta en AulaPLC Casino.
Puedes intentar un nuevo retiro cuando quieras.

Si crees que esto es un error o necesitas ayuda, contáctanos a aulaplcsoporte@gmail.com.

— Equipo AulaPLC
https://aulaplc.com
"""
        enviar_correo(
            correo_usuario,
            f"❌ Retiro rechazado — ${monto:,} CLP devueltos | AulaPLC Casino",
            cuerpo_rechazo
        )

    return jsonify({"ok": True})


# ── CASINO: WEBHOOK MERCADOPAGO ───────────────────────────
@app.route("/api/casino/webhook", methods=["POST"])
def casino_webhook():
    if not sdk or not db:
        return "", 200

    data  = request.get_json(silent=True) or {}
    topic = request.args.get("topic") or data.get("type", "")

    if topic not in ("payment", "payment.updated"):
        return "", 200

    payment_id = (
        str((data.get("data") or {}).get("id", ""))
        or request.args.get("id", "")
    )

    if not payment_id:
        return "", 200

    # Evitar doble acreditación (chequeo rápido, la protección real es el create() atómico de abajo)
    pago_ref = db.collection("mp_pagos").document(payment_id)
    if pago_ref.get().exists:
        return "", 200

    # Verificar pago con MP
    payment_info = sdk.payment().get(payment_id)
    payment      = payment_info.get("response", {})

    if payment.get("status") != "approved":
        return "", 200

    metadata = payment.get("metadata", {})
    uid      = metadata.get("uid", "")
    creditos = int(metadata.get("creditos", 0))

    if not uid or uid == "anonimo" or creditos <= 0:
        return "", 200

    # Marcar como procesado de forma ATÓMICA: create() falla si el documento
    # ya existe, evitando que dos webhooks simultáneos (reintentos de MP)
    # acrediten el mismo pago dos veces.
    try:
        pago_ref.create({
            "payment_id": payment_id,
            "uid":        uid,
            "creditos":   creditos,
            "procesado":  True,
            "fecha":      datetime.utcnow().isoformat()
        })
    except Exception:
        # Ya fue creado por otra petición concurrente: pago ya procesado
        return "", 200

    # Acreditar con transacción atómica
    user_ref = db.collection("usuarios").document(uid)

    @fs.transactional
    def acreditar(transaction, ref):
        snap     = ref.get(transaction=transaction)
        actuales = (snap.to_dict() or {}).get("casino_credits", 0)
        transaction.update(ref, {"casino_credits": actuales + creditos})

    try:
        acreditar(db.transaction(), user_ref)
    except Exception as e:
        pago_ref.delete()
        print(f"Error acreditando créditos: {e}")
        return "", 500

    return "", 200


# ── CASINO: RECUPERACIÓN DE PAGOS NO ACREDITADOS ──────────
# Endpoint temporal protegido. Revisa los pagos aprobados en MercadoPago
# de los últimos N días y acredita los que falten en Firestore (casos en
# que el webhook no pudo escribir porque Firebase Admin estaba mal
# configurado). Requiere header X-Recovery-Key con el valor de la
# variable de entorno RECOVERY_SECRET_KEY.
@app.route("/api/casino/recuperar-pagos", methods=["POST"])
def casino_recuperar_pagos():
    secret = os.environ.get("RECOVERY_SECRET_KEY", "")
    if not secret or request.headers.get("X-Recovery-Key", "") != secret:
        return jsonify({"error": "No autorizado"}), 401

    if not sdk or not db:
        return jsonify({"error": "Servicio no disponible"}), 503

    dias = int((request.get_json(silent=True) or {}).get("dias", 30))
    desde = (datetime.utcnow() - __import__("datetime").timedelta(days=dias)).strftime("%Y-%m-%dT00:00:00.000-00:00")

    resultado = {
        "revisados":          0,
        "ya_acreditados":     0,
        "recien_acreditados": [],
        "sin_metadata":       [],
        "errores":            []
    }

    offset = 0
    limit  = 50

    while True:
        search = sdk.payment().search({
            "range":        "date_created",
            "begin_date":   desde,
            "end_date":     "NOW",
            "sort":         "date_created",
            "criteria":     "desc",
            "offset":       offset,
            "limit":        limit
        })

        results = (search.get("response") or {}).get("results", [])
        if not results:
            break

        for payment in results:
            resultado["revisados"] += 1

            if payment.get("status") != "approved":
                continue

            payment_id = str(payment.get("id", ""))
            if not payment_id:
                continue

            pago_ref = db.collection("mp_pagos").document(payment_id)
            if pago_ref.get().exists:
                resultado["ya_acreditados"] += 1
                continue

            metadata = payment.get("metadata", {}) or {}
            uid      = metadata.get("uid", "")
            creditos = int(metadata.get("creditos", 0) or 0)

            if not uid or uid == "anonimo" or creditos <= 0:
                resultado["sin_metadata"].append(payment_id)
                continue

            try:
                pago_ref.create({
                    "payment_id": payment_id,
                    "uid":        uid,
                    "creditos":   creditos,
                    "procesado":  True,
                    "fecha":      datetime.utcnow().isoformat(),
                    "via":        "recuperacion_manual"
                })
            except Exception:
                resultado["ya_acreditados"] += 1
                continue

            user_ref = db.collection("usuarios").document(uid)

            @fs.transactional
            def acreditar(transaction, ref):
                snap     = ref.get(transaction=transaction)
                actuales = (snap.to_dict() or {}).get("casino_credits", 0)
                transaction.update(ref, {"casino_credits": actuales + creditos})

            try:
                acreditar(db.transaction(), user_ref)
                resultado["recien_acreditados"].append({
                    "payment_id": payment_id,
                    "uid":        uid,
                    "creditos":   creditos
                })
            except Exception as e:
                pago_ref.delete()
                resultado["errores"].append({"payment_id": payment_id, "uid": uid, "error": str(e)})

        if len(results) < limit:
            break
        offset += limit

    return jsonify(resultado)


# ════════════════════════════════════════════════════════════════
#  CURSOS PREMIUM (Checkout Pro MercadoPago)
#  Mismo patrón que el casino: preferencia de pago + webhook que
#  verifica contra la API de MP y escribe en Firestore de forma
#  atómica para evitar doble procesamiento.
# ════════════════════════════════════════════════════════════════

# Catálogo de cursos premium habilitados para compra.
# Para agregar otro curso a futuro, solo se agrega una entrada aquí;
# no hay que tocar el resto de la lógica de pago/webhook.
CURSOS_PREMIUM = {
    "tia-portal": {
        "titulo": "Curso PLC Siemens TIA Portal — Acceso Premium",
        "precio": 1990,       # CLP (MercadoPago)
        "precio_usd": 10,     # USD (PayPal)
    },
    # "hmi-scada": {"titulo": "Curso HMI/SCADA — Acceso Premium", "precio": 1990, "precio_usd": 10},

    # VM Rockwell Completa (/software): solo se vende vía PayPal en USD,
    # por eso no tiene "precio" en CLP (no se usa el flujo de MercadoPago
    # para este producto). "return_path" indica a qué página volver
    # después del pago (por defecto es /cursos/{curso_id}).
    "vm-rockwell-completa": {
        "titulo": "VM Rockwell Completa x2 — Windows 7 + Windows XP (RSLogix 500 + RSLogix 5000 + Studio 5000)",
        "precio_usd": 19.9,    # USD (PayPal)
        "return_path": "/software",
    },

    # VM Siemens TIA Portal V16 (/software): también solo PayPal en USD.
    "vm-siemens-tia-v16": {
        "titulo": "VM Siemens TIA Portal V16 + PLCSIM (VM completa)",
        "precio_usd": 19.9,    # USD (PayPal)
        "return_path": "/software",
    },

    # Programaciones industriales (RSLogix 5000 + TIA Portal): solo PayPal en USD.
    "programaciones-industriales": {
        "titulo": "Programaciones Industriales (RSLogix 5000 + TIA Portal + HMI PanelView / Monitouch)",
        "precio_usd": 9.9,    # USD (PayPal)
        "return_path": "/software",
    },
}


def _premium_doc_id(uid, curso_id):
    return f"{uid}_{curso_id}"


# Links de descarga que NO deben estar en el HTML (para que no se vean con
# "Inspeccionar" antes de pagar). Se entregan solo a través del endpoint de
# abajo, y solo si el uid ya tiene acceso premium confirmado en Firestore.
DESCARGAS_PREMIUM = {
    "vm-rockwell-completa": "https://drive.google.com/file/d/14waNfQmT8nn1yt3jReSOnLbyZvr41l34/view?usp=sharing",
    # Segunda VM de la compra "VM Rockwell Completa" (mismo pago, 2 máquinas).
    "vm-rockwell-completa-2": "https://drive.google.com/file/d/1YGqgEVqJD65LisfyKpFMAEnmeAMtcV1K/view?usp=sharing",
    "vm-siemens-tia-v16": "https://drive.google.com/file/d/1FnoZdgxTs1xGBa-xHWSLaImXMksJZW3i/view?usp=sharing",
    # Programaciones industriales (se desbloquea con la compra de $9.9 USD).
    "programaciones-industriales": "https://drive.google.com/file/d/11Ca_vQKFaPwFElSI3mpZRltQ17_SSIm-/view?usp=sharing",
}

# Descargas que no se compran por separado: el acceso se valida contra el
# producto indicado. Ej: la 2ª VM Rockwell se desbloquea con la misma compra
# de "vm-rockwell-completa".
DESCARGAS_ACCESO_DE = {
    "vm-rockwell-completa-2": "vm-rockwell-completa",
}


# ── CURSOS: OBTENER LINK DE DESCARGA (solo si ya pagó) ────────────
@app.route("/api/cursos/<curso_id>/descarga", methods=["GET"])
def cursos_descarga(curso_id):
    if curso_id not in DESCARGAS_PREMIUM:
        return jsonify({"error": "Sin descarga configurada para este producto"}), 404

    uid = request.args.get("uid", "").strip()
    if not uid or uid == "anonimo":
        return jsonify({"error": "Debes iniciar sesión para descargar"}), 401

    if not db:
        return jsonify({"error": "Servicio no disponible"}), 503

    producto_acceso = DESCARGAS_ACCESO_DE.get(curso_id, curso_id)
    doc = db.collection("premium_access").document(_premium_doc_id(uid, producto_acceso)).get()
    if not doc.exists:
        return jsonify({"error": "Todavía no tienes acceso a esta descarga"}), 403

    url = DESCARGAS_PREMIUM[curso_id]
    if not url.startswith("http"):
        # Link aún sin configurar: no entregar el texto placeholder.
        return jsonify({"error": "La descarga aún no está disponible, escríbenos a soporte"}), 503

    return jsonify({"url": url})


# ── CURSOS: CONSULTAR SI EL USUARIO TIENE ACCESO PREMIUM ─────────
@app.route("/api/cursos/<curso_id>/acceso", methods=["GET"])
def cursos_acceso(curso_id):
    if curso_id not in CURSOS_PREMIUM:
        return jsonify({"error": "Curso no válido"}), 404

    uid = request.args.get("uid", "").strip()
    if not uid or uid == "anonimo":
        return jsonify({"tiene_acceso": False})

    if not db:
        return jsonify({"error": "Servicio no disponible"}), 503

    doc = db.collection("premium_access").document(_premium_doc_id(uid, curso_id)).get()
    return jsonify({"tiene_acceso": doc.exists})


# ── CURSOS: TOTAL DE COMPRADORES (contador público) ──────────────
# Cuenta los accesos premium confirmados de un producto. Es público porque
# solo devuelve un número (sin uids ni datos de nadie).
# COMPRAS_PREVIAS permite sumar ventas hechas fuera del sistema (que no
# tengan documento en premium_access). Déjalo en 0 si las 18 y 34 compras
# ya están registradas en Firestore.
COMPRAS_PREVIAS = {
    "vm-rockwell-completa": 0,
    "vm-siemens-tia-v16":   0,
    # Ventas hechas fuera del sistema: se suman al contador público.
    "programaciones-industriales": 8,
}

@app.route("/api/cursos/<curso_id>/total-compras", methods=["GET"])
def cursos_total_compras(curso_id):
    if curso_id not in CURSOS_PREMIUM:
        return jsonify({"error": "Curso no válido"}), 404
    if not db:
        return jsonify({"error": "Servicio no disponible"}), 503

    try:
        query = db.collection("premium_access").where("curso_id", "==", curso_id)
        try:
            # Agregación count(): no descarga los documentos, solo cuenta.
            total = query.count().get()[0][0].value
        except Exception:
            # Respaldo para versiones viejas de firebase-admin.
            total = sum(1 for _ in query.stream())
    except Exception as e:
        print(f"Error contando compras de {curso_id}: {e}")
        return jsonify({"error": "No se pudo obtener el total"}), 500

    return jsonify({"total": int(total) + COMPRAS_PREVIAS.get(curso_id, 0)})


# ── CURSOS: CREAR PREFERENCIA DE PAGO (Checkout Pro) ──────────────
@app.route("/api/cursos/<curso_id>/comprar", methods=["POST"])
def cursos_comprar(curso_id):
    if curso_id not in CURSOS_PREMIUM:
        return jsonify({"error": "Curso no válido"}), 404

    if not sdk:
        return jsonify({"error": "Pagos no configurados"}), 503
    if not db:
        return jsonify({"error": "Servicio no disponible"}), 503

    data = request.get_json(silent=True) or {}
    uid  = str(data.get("uid", "")).strip()

    if not uid or uid == "anonimo":
        return jsonify({"error": "Debes iniciar sesión para comprar"}), 401

    # Verificar que el uid corresponda a un usuario real registrado
    user_snap = db.collection("usuarios").document(uid).get()
    if not user_snap.exists:
        return jsonify({"error": "Usuario no válido"}), 401

    # Si ya tiene acceso, no generar otra preferencia de pago
    acceso_ref = db.collection("premium_access").document(_premium_doc_id(uid, curso_id))
    if acceso_ref.get().exists:
        return jsonify({"error": "Ya tienes acceso a este curso"}), 400

    curso = CURSOS_PREMIUM[curso_id]

    preference_data = {
        "items": [{
            "title":       curso["titulo"],
            "quantity":    1,
            "unit_price":  curso["precio"],
            "currency_id": "CLP"
        }],
        "metadata": {
            "uid":      uid,
            "curso_id": curso_id
        },
        "back_urls": {
            "success": f"https://aulaplc.com/cursos/{curso_id}?mp_status=approved",
            "failure": f"https://aulaplc.com/cursos/{curso_id}?mp_status=failure",
            "pending": f"https://aulaplc.com/cursos/{curso_id}?mp_status=pending"
        },
        "auto_return":      "approved",
        "notification_url": "https://aulaplc.com/api/cursos/webhook"
    }

    result = sdk.preference().create(preference_data)

    if result["status"] != 201:
        return jsonify({"error": "Error MercadoPago"}), 500

    return jsonify({"init_point": result["response"]["init_point"]})


# ── CURSOS: WEBHOOK MERCADOPAGO ───────────────────────────────────
@app.route("/api/cursos/webhook", methods=["POST"])
def cursos_webhook():
    if not sdk or not db:
        return "", 200

    data  = request.get_json(silent=True) or {}
    topic = request.args.get("topic") or data.get("type", "")

    if topic not in ("payment", "payment.updated"):
        return "", 200

    payment_id = (
        str((data.get("data") or {}).get("id", ""))
        or request.args.get("id", "")
    )

    if not payment_id:
        return "", 200

    # Evitar doble procesamiento (chequeo rápido, la protección real es el
    # create() atómico de abajo)
    pago_ref = db.collection("mp_pagos_cursos").document(payment_id)
    if pago_ref.get().exists:
        return "", 200

    # Verificar el pago directamente con MercadoPago (no confiar en el body)
    payment_info = sdk.payment().get(payment_id)
    payment      = payment_info.get("response", {})

    if payment.get("status") != "approved":
        return "", 200

    metadata = payment.get("metadata", {})
    uid      = metadata.get("uid", "")
    curso_id = metadata.get("curso_id", "")

    if not uid or uid == "anonimo" or curso_id not in CURSOS_PREMIUM:
        return "", 200

    # Registrar el pago de forma ATÓMICA: create() falla si el documento ya
    # existe, evitando que reintentos simultáneos del webhook procesen el
    # mismo pago dos veces.
    try:
        pago_ref.create({
            "payment_id": payment_id,
            "uid":        uid,
            "curso_id":   curso_id,
            "procesado":  True,
            "fecha":      datetime.utcnow().isoformat()
        })
    except Exception:
        # Ya fue creado por otra petición concurrente: pago ya procesado
        return "", 200

    # Otorgar el acceso premium (idempotente: set() simplemente confirma el
    # acceso si por algún motivo ya existía)
    acceso_ref = db.collection("premium_access").document(_premium_doc_id(uid, curso_id))
    try:
        acceso_ref.set({
            "uid":        uid,
            "curso_id":   curso_id,
            "payment_id": payment_id,
            "fecha":      datetime.utcnow().isoformat()
        })
    except Exception as e:
        pago_ref.delete()
        print(f"Error otorgando acceso premium: {e}")
        return "", 500

    return "", 200


# ════════════════════════════════════════════════════════════════
#  CURSOS PREMIUM — PAYPAL (pago en USD, para usuarios en inglés)
#  Mismo resultado final que MercadoPago: escribe en
#  premium_access/{uid}_{curso_id}. La diferencia es que PayPal no
#  cobra automáticamente al aprobar la orden — hay que capturarla
#  explícitamente, lo que se hace acá mismo al recibir el webhook
#  CHECKOUT.ORDER.APPROVED.
# ════════════════════════════════════════════════════════════════

# ── CURSOS: CREAR ORDEN DE PAGO (PayPal Orders API v2) ────────────
@app.route("/api/cursos/<curso_id>/comprar-paypal", methods=["POST"])
def cursos_comprar_paypal(curso_id):
    if curso_id not in CURSOS_PREMIUM:
        return jsonify({"error": "Curso no válido"}), 404

    if not PAYPAL_CLIENT_ID or not PAYPAL_CLIENT_SECRET:
        return jsonify({"error": "Pagos con PayPal no configurados"}), 503
    if not db:
        return jsonify({"error": "Servicio no disponible"}), 503

    data = request.get_json(silent=True) or {}
    uid  = str(data.get("uid", "")).strip()

    if not uid or uid == "anonimo":
        return jsonify({"error": "Debes iniciar sesión para comprar"}), 401

    # Verificar que el uid corresponda a un usuario real registrado
    user_snap = db.collection("usuarios").document(uid).get()
    if not user_snap.exists:
        return jsonify({"error": "Usuario no válido"}), 401

    # Si ya tiene acceso, no generar otra orden de pago
    acceso_ref = db.collection("premium_access").document(_premium_doc_id(uid, curso_id))
    if acceso_ref.get().exists:
        return jsonify({"error": "Ya tienes acceso a este curso"}), 400

    curso      = CURSOS_PREMIUM[curso_id]
    precio_usd = curso.get("precio_usd")
    if not precio_usd:
        return jsonify({"error": "Curso sin precio en USD configurado"}), 400

    try:
        token = _paypal_token()
    except Exception as e:
        print(f"Error obteniendo token PayPal: {e}")
        return jsonify({"error": "Error PayPal"}), 500

    # El uid y el curso viajan en custom_id: es lo único que el webhook
    # de PayPal nos devuelve para saber a quién otorgarle el acceso.
    return_path = curso.get("return_path", f"/cursos/{curso_id}")
    order_data = {
        "intent": "CAPTURE",
        "purchase_units": [{
            "custom_id":   f"{uid}|{curso_id}",
            "description": curso["titulo"][:127],
            "amount": {
                "currency_code": "USD",
                "value": f"{precio_usd:.2f}"
            }
        }],
        "application_context": {
            "brand_name":  "AULAPLC",
            "return_url":  f"https://aulaplc.com{return_path}?paypal_status=approved",
            "cancel_url":  f"https://aulaplc.com{return_path}?paypal_status=cancelled",
            "user_action": "PAY_NOW",
        }
    }

    try:
        resp = requests.post(
            f"{PAYPAL_API_BASE}/v2/checkout/orders",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json=order_data,
            timeout=15,
        )
    except Exception as e:
        print(f"Error creando orden PayPal: {e}")
        return jsonify({"error": "Error PayPal"}), 500

    if resp.status_code not in (200, 201):
        print(f"Error creando orden PayPal: {resp.status_code} {resp.text}")
        return jsonify({"error": "Error PayPal"}), 500

    order       = resp.json()
    approve_url = next((l["href"] for l in order.get("links", []) if l.get("rel") == "approve"), None)

    if not approve_url:
        return jsonify({"error": "Error PayPal"}), 500

    # Se devuelve con la misma clave "init_point" que usa MercadoPago para
    # que el frontend pueda reusar exactamente el mismo código de redirección.
    return jsonify({"init_point": approve_url})


# ── CURSOS: CONFIRMAR ORDEN PAYPAL AL VOLVER (respaldo del webhook) ──
# PayPal redirige al comprador de vuelta a return_url apenas aprueba la
# orden (antes de que el webhook llegue, y a veces sin que llegue nunca si
# PAYPAL_WEBHOOK_ID no está configurado o el webhook no quedó bien suscrito
# en el dashboard de PayPal). Este endpoint permite que el propio frontend,
# justo al volver de PayPal con "token" (el order id) en la URL, confirme y
# capture la orden directamente y otorgue el acceso al toque, sin depender
# de que el webhook funcione. Es idempotente porque reusa
# _otorgar_acceso_paypal, así que no hay problema si el webhook además llega
# más tarde y también intenta otorgar el mismo acceso.
@app.route("/api/cursos/<curso_id>/confirmar-paypal", methods=["POST"])
def cursos_confirmar_paypal(curso_id):
    if curso_id not in CURSOS_PREMIUM:
        return jsonify({"error": "Curso no válido"}), 404
    if not PAYPAL_CLIENT_ID or not PAYPAL_CLIENT_SECRET:
        return jsonify({"error": "Pagos con PayPal no configurados"}), 503
    if not db:
        return jsonify({"error": "Servicio no disponible"}), 503

    data     = request.get_json(silent=True) or {}
    uid      = str(data.get("uid", "")).strip()
    order_id = str(data.get("order_id", "")).strip()

    if not uid or uid == "anonimo" or not order_id:
        return jsonify({"error": "Datos incompletos"}), 400

    try:
        token = _paypal_token()
    except Exception as e:
        print(f"Error obteniendo token PayPal (confirmar): {e}")
        return jsonify({"error": "Error PayPal"}), 500

    try:
        resp = requests.get(
            f"{PAYPAL_API_BASE}/v2/checkout/orders/{order_id}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=15,
        )
        resp.raise_for_status()
        order = resp.json()
    except Exception as e:
        print(f"Error consultando orden PayPal {order_id}: {e}")
        return jsonify({"error": "Error PayPal"}), 500

    # El custom_id ("uid|curso_id") se lee de la respuesta de la propia API
    # de PayPal, nunca del body que manda el cliente: así nos aseguramos de
    # que el uid/curso que se están desbloqueando son los que de verdad
    # pagaron esta orden específica.
    custom_id = ""
    for pu in order.get("purchase_units", []):
        custom_id = pu.get("custom_id", "")
        if custom_id:
            break

    if custom_id != f"{uid}|{curso_id}":
        return jsonify({"error": "La orden no corresponde a este usuario o curso"}), 403

    status = order.get("status", "")

    if status == "APPROVED":
        try:
            cap_resp = requests.post(
                f"{PAYPAL_API_BASE}/v2/checkout/orders/{order_id}/capture",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                timeout=15,
            )
            if cap_resp.status_code not in (200, 201):
                print(f"Error capturando orden PayPal {order_id}: {cap_resp.status_code} {cap_resp.text}")
        except Exception as e:
            print(f"Error capturando orden PayPal {order_id}: {e}")
    elif status != "COMPLETED":
        return jsonify({"error": f"La orden todavía no está aprobada (estado: {status})"}), 400

    _otorgar_acceso_paypal(order_id, custom_id)

    acceso_ref     = db.collection("premium_access").document(_premium_doc_id(uid, curso_id))
    tiene_acceso   = acceso_ref.get().exists
    return jsonify({"tiene_acceso": tiene_acceso})


def _otorgar_acceso_paypal(payment_id, custom_id):
    """Otorga acceso premium a partir del custom_id ('uid|curso_id') que
    viaja en la orden de PayPal. Idempotente: si el pago ya fue
    procesado o el acceso ya existía, no hace nada distinto."""
    if not custom_id or "|" not in custom_id:
        return
    uid, curso_id = custom_id.split("|", 1)
    if not uid or curso_id not in CURSOS_PREMIUM:
        return

    # Evitar doble procesamiento del mismo pago (create() es atómico:
    # falla si el documento ya existe)
    pago_ref = db.collection("paypal_pagos_cursos").document(payment_id)
    try:
        pago_ref.create({
            "payment_id": payment_id,
            "uid":        uid,
            "curso_id":   curso_id,
            "procesado":  True,
            "fecha":      datetime.utcnow().isoformat()
        })
    except Exception:
        # Ya fue creado por otra petición concurrente (o por el otro
        # evento de webhook): pago ya procesado
        return

    acceso_ref = db.collection("premium_access").document(_premium_doc_id(uid, curso_id))
    try:
        acceso_ref.set({
            "uid":        uid,
            "curso_id":   curso_id,
            "payment_id": payment_id,
            "metodo":     "paypal",
            "fecha":      datetime.utcnow().isoformat()
        })
    except Exception as e:
        pago_ref.delete()
        print(f"Error otorgando acceso premium (PayPal): {e}")


def _verificar_firma_webhook_paypal(token, event):
    """Verifica contra la propia API de PayPal que el webhook recibido es
    auténtico (no confiar nunca en el body solo). Devuelve True/False."""
    if not PAYPAL_WEBHOOK_ID:
        print("Webhook PayPal: falta configurar PAYPAL_WEBHOOK_ID, se ignora por seguridad")
        return False

    verify_payload = {
        "auth_algo":         request.headers.get("Paypal-Auth-Algo", ""),
        "cert_url":          request.headers.get("Paypal-Cert-Url", ""),
        "transmission_id":   request.headers.get("Paypal-Transmission-Id", ""),
        "transmission_sig":  request.headers.get("Paypal-Transmission-Sig", ""),
        "transmission_time": request.headers.get("Paypal-Transmission-Time", ""),
        "webhook_id":        PAYPAL_WEBHOOK_ID,
        "webhook_event":     event,
    }

    try:
        resp = requests.post(
            f"{PAYPAL_API_BASE}/v1/notifications/verify-webhook-signature",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json=verify_payload,
            timeout=15,
        )
    except Exception as e:
        print(f"Error verificando firma de webhook PayPal: {e}")
        return False

    return resp.status_code == 200 and resp.json().get("verification_status") == "SUCCESS"


# ── CURSOS: WEBHOOK PAYPAL ─────────────────────────────────────────
@app.route("/api/cursos/paypal-webhook", methods=["POST"])
def cursos_paypal_webhook():
    if not db or not PAYPAL_CLIENT_ID or not PAYPAL_CLIENT_SECRET:
        return "", 200

    event      = request.get_json(silent=True) or {}
    event_type = event.get("event_type", "")

    if event_type not in ("CHECKOUT.ORDER.APPROVED", "PAYMENT.CAPTURE.COMPLETED"):
        return "", 200

    try:
        token = _paypal_token()
    except Exception as e:
        print(f"Error obteniendo token PayPal (webhook): {e}")
        return "", 200

    if not _verificar_firma_webhook_paypal(token, event):
        print("Webhook PayPal: firma inválida, se ignora")
        return "", 200

    resource = event.get("resource", {})

    if event_type == "CHECKOUT.ORDER.APPROVED":
        # PayPal no cobra solo con la aprobación: hay que capturar la
        # orden explícitamente. Una vez capturada, PayPal dispara además
        # PAYMENT.CAPTURE.COMPLETED (por eso _otorgar_acceso_paypal es
        # idempotente: no importa si se otorga el acceso desde acá o
        # desde ese otro evento, o desde ambos).
        order_id  = resource.get("id", "")
        custom_id = ""
        for pu in resource.get("purchase_units", []):
            custom_id = pu.get("custom_id", "")
            if custom_id:
                break

        if not order_id or not custom_id:
            return "", 200

        try:
            requests.post(
                f"{PAYPAL_API_BASE}/v2/checkout/orders/{order_id}/capture",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                timeout=15,
            )
        except Exception as e:
            print(f"Error capturando orden PayPal {order_id}: {e}")

        _otorgar_acceso_paypal(order_id, custom_id)
        return "", 200

    if event_type == "PAYMENT.CAPTURE.COMPLETED":
        if resource.get("status") != "COMPLETED":
            return "", 200
        payment_id = resource.get("id", "")
        custom_id  = resource.get("custom_id", "")
        _otorgar_acceso_paypal(payment_id, custom_id)
        return "", 200

    return "", 200



# ── SITEMAP ───────────────────────────────────────────────
@app.route("/sitemap.xml")
def sitemap():
    pages = [
        {"url": "/cursos",            "priority": "1.0", "changefreq": "weekly"},
        {"url": "/simulador-plc",     "priority": "0.9", "changefreq": "weekly"},
        {"url": "/simulador-vfd",     "priority": "0.9", "changefreq": "weekly"},
        {"url": "/cursos/tia-portal", "priority": "0.8", "changefreq": "monthly"},
        {"url": "/cursos/hmi-scada",  "priority": "0.8", "changefreq": "monthly"},
        {"url": "/comunidad",         "priority": "0.7", "changefreq": "daily"},
        {"url": "/dudas",             "priority": "0.6", "changefreq": "weekly"},
        {"url": "/tienda",            "priority": "0.6", "changefreq": "weekly"},
    ]
    today = datetime.utcnow().strftime("%Y-%m-%d")
    xml   = '<?xml version="1.0" encoding="UTF-8"?>\n'
    xml  += '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
    for page in pages:
        xml += (
            f'  <url>\n'
            f'    <loc>https://aulaplc.com{page["url"]}</loc>\n'
            f'    <lastmod>{today}</lastmod>\n'
            f'    <changefreq>{page["changefreq"]}</changefreq>\n'
            f'    <priority>{page["priority"]}</priority>\n'
            f'  </url>\n'
        )
    xml += '</urlset>'
    return Response(xml, mimetype="application/xml")


# ── ROBOTS.TXT ────────────────────────────────────────────
@app.route("/robots.txt")
def robots():
    content = (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /static/\n\n"
        "Sitemap: https://aulaplc.com/sitemap.xml\n"
    )
    return Response(content, mimetype="text/plain")


if __name__ == "__main__":
    app.run(debug=True)