# Bot de señales ATR diario (zona 2–3) · BingX → Telegram

Escanea **todos los perpetuos USDT-M de cripto de BingX** (excluye acciones, forex, materias primas e índices) y te envía a Telegram una señal **LONG o SHORT** cuando el precio está entre **2 y 3 ATR diarios** del cierre de ayer **y** la vela de 5 minutos cerrada confirma la dirección.

No usa API key de BingX (solo datos públicos) y **no opera por ti**: solo avisa.

---

## 1. Qué detecta exactamente

```
cierre_ayer = cierre de la última vela diaria CERRADA
ATR_d       = ATR de Wilder (14) de velas diarias cerradas   (igual que ta.atr de Pine)
D           = (cierre de la vela 5m − cierre_ayer) / ATR_d
```

Hay candidato cuando `2.0 ≤ |D| ≤ 3.0`. El signo de D dice hacia dónde se ha estirado el precio, pero **el bot no adivina la dirección**: exige confirmación en la vela de 5m ya cerrada (no repinta).

| Setup | Dirección | Obligatorio | Además, al menos 2 de 3 |
|---|---|---|---|
| **Reversión** | contra el movimiento (D>0 → SHORT, D<0 → LONG) | vela de rechazo (mecha ≥ 40 % o cierre bajo el mínimo anterior) | RSI agotado y girando · volumen clímax (≥1.5× media) · precio estirado ≥2 ATR(5m) de la EMA21 |
| **Continuación** | a favor (D>0 → LONG, D<0 → SHORT) | vela de impulso (cuerpo ≥50 %, cierre en el 30 % extremo) + ruptura del máx/mín de las últimas 12 velas | EMA9/EMA21 alineadas · volumen ≥1.5× media · RSI con recorrido (≤85) |

Si no hay confirmación, **no hay señal**. Esto es deliberado: preferimos pocas señales a muchas dudosas.

**Plan de la señal**
- Entrada = cierre de la vela de 5m que confirma.
- Stop = más allá del extremo reciente (reversión: últimas 4 velas; continuación: vela de impulso y anterior) + colchón de 0.25 ATR(5m). Mínimo 0.8 y máximo 3.5 ATR(5m): si no cabe, se descarta.
- Reversión: TP1/TP2 = próximos niveles de ATR diario hacia el cierre de ayer (múltiplos de 0.5). Continuación: 1.5R y 3R.
- Filtros: beneficio/riesgo a TP1 ≥ 1.2 y coste ida y vuelta (0.16 %) ≤ 0.25 R (mismos parámetros que tu Pine).
- Antiduplicados: 90 min por símbolo. Máximo 8 mensajes por vela de 5m (en caídas masivas muchas monedas cruzan a la vez).

## 2. Ejemplo de mensaje

```
🔴 SHORT · SOL-USDT
Setup: Reversión (contra el movimiento)
Posición: +2.43 ATR diario ↑ (zona 2–3 del cierre de ayer)

Entrada: 182.45 (cierre vela 5m)
Stop: 184.10 (+0.90%)
TP1: 177.80 (−2.55% · 2.8R · nivel +1.5 ATR diario)
TP2: ...
Confluencias 3/4: ✅ Rechazo ✅ RSI agotado ▫️ Volumen ✅ Estirado
```

## 3. Puesta en marcha (≈15 min)

### a) Crear el bot de Telegram
1. En Telegram habla con **@BotFather** → `/newbot` → copia el **token**.
2. Escribe cualquier mensaje a tu bot nuevo (o añádelo a tu grupo/canal como administrador).
3. Abre en el navegador `https://api.telegram.org/bot<TU_TOKEN>/getUpdates` y busca `"chat":{"id": ...}`. Ese número es tu **TELEGRAM_CHAT_ID** (en grupos es negativo).

### b) Subir a GitHub
Crea un repositorio **privado** y sube **todos los archivos de este zip tal cual** (están planos, sin carpetas). No subas ningún `.env` con tu token.

### c) Desplegar en Railway
1. railway.com → **New Project → Deploy from GitHub repo** → elige el repositorio.
2. En el servicio → **Variables** → añade `TELEGRAM_BOT_TOKEN` y `TELEGRAM_CHAT_ID`.
3. **Settings → Region**: si en los logs ves `HTTP 403` / `HTTP 451` de BingX, cambia la región (prueba Southeast Asia/Singapur). Algunas regiones de Railway salen con IPs que ciertas exchanges bloquean.
4. Mira **Deploy Logs**. Al arrancar tarda ~1–2 min en cargar el histórico diario y recibirás un mensaje `🚀 Bot de señales iniciado` con el número de monedas monitorizadas.

Railway detecta Python por `requirements.txt` y arranca con `railway.json` (`python -u main.py`). No necesita puerto ni dominio: es un *worker*.

**Opcional (recomendado):** Volume en `/data` y variable `STATE_FILE=/data/state.json`, para que el antiduplicados sobreviva a reinicios. Sin Volume, tras un redeploy puede repetirse alguna señal reciente.

## 4. Ajustes (variables de entorno)

Ver `.env.example`. Los más útiles:

| Variable | Defecto | Para qué |
|---|---|---|
| `SIGNAL_MODE` | `auto` | `reversal` o `continuation` para usar solo un setup |
| `MIN_CONFLUENCE` | `2` | 3 = muy selectivo · 1 = más señales, menos fiables |
| `MIN_QUOTE_VOLUME_USDT` | `1000000` | liquidez mínima 24h |
| `ZONE_MIN` / `ZONE_MAX` | `2.0` / `3.0` | zona de ATR diario |
| `EXCLUDE_SYMBOLS` / `ONLY_SYMBOLS` | vacío | listas separadas por coma |
| `DRY_RUN` | `false` | `true` = solo log, no envía a Telegram |

## 5. Pruebas y backtest

```bash
pip install -r requirements.txt
python -m unittest -v test_bot        # 26 pruebas offline con datos sintéticos
DRY_RUN=true python main.py           # ver el bot funcionando sin enviar nada
python backtest.py --days 30 --top 30 # mide la estrategia con histórico real de BingX
```

El backtest usa **exactamente el mismo código de señales** que el bot. Si sale mal o con pocas operaciones, **no operes con esto**: ajusta o descarta.

## 6. Limitaciones (léelo)

- **La ventaja no está demostrada.** La literatura sobre cripto en intradía documenta tanto momentum como reversión; por eso el bot pide confirmación, pero eso no garantiza rentabilidad. Valida con `backtest.py` y con tamaño mínimo antes de arriesgar dinero.
- Las señales salen ~8 s después del cierre de cada vela de 5m. El precio de entrada real puede diferir (deslizamiento, spread).
- El backtest no incluye funding, latencia ni liquidez real; los resultados son optimistas por naturaleza.
- Las velas diarias de BingX swap se asumen ancladas a 00:00 UTC (el bot solo usa días ya cerrados, sea cual sea el anclaje).
- No es consejo financiero. Usa stops y riesgo pequeño por operación.
