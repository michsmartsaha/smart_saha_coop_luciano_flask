import os
import re
import time
import uuid
import requests
try:
    from flask import current_app
except ImportError:
    current_app = None


class SmsService:
    """
    Service d'envoi de SMS d'alerte incendie aux agriculteurs à Madagascar.
    Fournisseur principal : Passerelle SMSko (Befiana Cloud)
    Couverture multi-opérateurs à Madagascar (Telma/Yas, Orange, Airtel).
    Fournisseur alternatif / de secours : mapi.mg (Ibonia).
    """

    _cached_token = None
    _token_expires_at = 0

    @staticmethod
    def normalize_phone_e164(phone: str) -> str:
        """
        Normalise un numéro de téléphone malgache au format international E.164 (ex: +261341234567)
        requis par l'API SMSko de Befiana Cloud.
        Exemples :
          - '0341234567'    -> '+261341234567'
          - '+261341234567' -> '+261341234567'
          - '261341234567'  -> '+261341234567'
          - '034 12 345 67' -> '+261341234567'
          - '341234567'     -> '+261341234567'
          - '0321234567'    -> '+261321234567'
        """
        if not phone:
            return ""

        cleaned = re.sub(r"[^\d+]", "", str(phone).strip())

        # Supprimer indicatif international Madagascar (+261 ou 261)
        if cleaned.startswith("+261"):
            digits = cleaned[4:]
        elif cleaned.startswith("261") and len(cleaned) == 12:
            digits = cleaned[3:]
        elif cleaned.startswith("0"):
            digits = cleaned[1:]
        elif len(cleaned) == 9 and cleaned.startswith("3"):
            digits = cleaned
        elif cleaned.startswith("+"):
            return cleaned
        else:
            digits = cleaned

        # Supprimer d'éventuels zéros en tête
        digits = digits.lstrip("0")

        # Numéro mobile malgache valide : exactement 9 chiffres commençant par 3 (32, 33, 34, 37, 38)
        if len(digits) == 9 and digits.startswith("3"):
            return f"+261{digits}"

        # Numéro international valide
        if cleaned.startswith("+") and len(cleaned) >= 10:
            return cleaned

        return ""

    @staticmethod
    def normalize_phone_local(phone: str) -> str:
        """
        Normalise un numéro de téléphone malgache au format local à 10 chiffres (ex: 0341234567)
        utilisé par mapi.mg.
        """
        e164 = SmsService.normalize_phone_e164(phone)
        if e164.startswith("+261") and len(e164) == 13:
            return f"0{e164[4:]}"
        return phone

    @classmethod
    def normalize_phone(cls, phone: str) -> str:
        """
        Alias rétro-compatible : normalise selon le fournisseur actif.
        """
        cfg = cls.get_api_config()
        if cfg.get("provider") == "befiana":
            return cls.normalize_phone_e164(phone)
        return cls.normalize_phone_local(phone)

    @staticmethod
    def get_api_config():
        """
        Récupère la configuration SMS depuis l'environnement ou Flask config.
        """
        if not os.getenv("BEFIANA_SMS_API_KEY") and not os.getenv("MAPI_USERNAME"):
            try:
                from dotenv import load_dotenv
                env_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".env"))
                load_dotenv(env_path)
            except Exception:
                pass

        # Fallback de lecture directe du fichier .env si dotenv n'est pas installé
        if not os.getenv("BEFIANA_SMS_API_KEY"):
            env_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".env"))
            if os.path.exists(env_path):
                try:
                    with open(env_path, "r", encoding="utf-8") as f:
                        for line in f:
                            line = line.strip()
                            if line and not line.startswith("#") and "=" in line:
                                k, v = line.split("=", 1)
                                k, v = k.strip(), v.strip().strip("'").strip('"')
                                if k and k not in os.environ:
                                    os.environ[k] = v
                except Exception:
                    pass

        provider = (os.getenv("SMS_PROVIDER") or "befiana").lower().strip()

        # Befiana Cloud (SMSko)
        befiana_key = os.getenv("BEFIANA_SMS_API_KEY")
        befiana_url = os.getenv("BEFIANA_SMS_API_URL", "https://api.befiana.cloud/api/sms/v2").rstrip("/")
        befiana_sender = os.getenv("BEFIANA_SENDER_NAME")  # optionnel

        # mapi.mg (alternative)
        mapi_user = os.getenv("MAPI_USERNAME")
        mapi_pass = os.getenv("MAPI_PASSWORD")
        mapi_url = os.getenv("MAPI_API_URL", "https://messaging.mapi.mg/api").rstrip("/")
        mapi_sender = os.getenv("MAPI_SENDER_ID", "SmartSaha")

        simulation_flag = (
            os.getenv("SMS_SIMULATION_MODE", "false").lower() == "true"
            or os.getenv("MAPI_SIMULATION_MODE", "false").lower() == "true"
        )

        is_simulation = simulation_flag
        if provider == "befiana":
            if not befiana_key or befiana_key.strip() in ("", "CHANGEME", "votre_cle"):
                is_simulation = True
        elif provider == "mapi":
            if not mapi_user or not mapi_pass or mapi_user.strip() in ("", "CHANGEME"):
                is_simulation = True

        return {
            "provider": provider,
            "is_simulation": is_simulation,
            # Befiana Cloud (SMSko)
            "befiana_key": befiana_key,
            "befiana_url": befiana_url,
            "befiana_sender": befiana_sender,
            # Mapi
            "mapi_user": mapi_user,
            "mapi_pass": mapi_pass,
            "mapi_url": mapi_url,
            "mapi_sender": mapi_sender,
        }

    @classmethod
    def _authenticate_mapi(cls, cfg: dict, force_refresh: bool = False) -> str:
        """Authentification auprès de mapi.mg (si configuré comme provider alternatif)."""
        now = time.time()
        if not force_refresh and cls._cached_token and now < cls._token_expires_at:
            return cls._cached_token

        login_url = f"{cfg['mapi_url']}/authentication/login"
        files = {
            "Username": (None, cfg["mapi_user"]),
            "Password": (None, cfg["mapi_pass"]),
        }

        try:
            res = requests.post(login_url, files=files, timeout=12)
            data = res.json() if res.status_code == 200 else {}
        except Exception as e:
            raise RuntimeError(f"Connexion impossible au serveur d'authentification mapi.mg : {e}")

        if res.status_code != 200 or not (data.get("status") is True or "token" in data):
            err_msg = data.get("message") or data.get("error") or res.text
            raise RuntimeError(f"Échec d'authentification mapi.mg (Code {res.status_code}) : {err_msg}")

        token = data.get("token")
        if not token:
            raise RuntimeError("Réponse mapi.mg invalide : aucun jeton reçu.")

        cls._cached_token = token
        cls._token_expires_at = now + 720
        return token

    @classmethod
    def _send_befiana_sms(cls, cfg: dict, recipient: str, msg_text: str) -> dict:
        """
        Envoi direct via l'API v2 de Befiana Cloud (SMSko).
        Doc: POST https://api.befiana.cloud/api/sms/v2/messages/
        """
        norm_phone = cls.normalize_phone_e164(recipient)
        if not norm_phone or len(norm_phone) != 13:
            raise ValueError(f"Numéro de téléphone malgache invalide ({recipient}). Format attendu : 0341234567 ou +261341234567")

        send_url = f"{cfg['befiana_url']}/messages/"
        headers = {
            "Authorization": f"Bearer {cfg['befiana_key']}",
            "Content-Type": "application/json",
            "Idempotency-Key": str(uuid.uuid4()),
            "Accept": "application/json",
        }
        payload = {
            "to": norm_phone,
            "text": msg_text,
        }
        if cfg.get("befiana_sender") and cfg["befiana_sender"].strip():
            payload["sender_name"] = cfg["befiana_sender"].strip()

        try:
            response = requests.post(send_url, json=payload, headers=headers, timeout=15)
            try:
                res_json = response.json()
            except Exception:
                res_json = {"raw": response.text}

            if response.status_code in (200, 201, 202) and "error" not in res_json:
                msg_id = res_json.get("id") or res_json.get("message_id")
                return {
                    "success": True,
                    "simulated": False,
                    "recipient": norm_phone,
                    "provider": "befiana (SMSko)",
                    "message_id": msg_id,
                    "status": res_json.get("status", "accepted"),
                    "response": res_json,
                }
            else:
                err = res_json.get("error") or {}
                if isinstance(err, dict):
                    err_details = err.get("details") or {}
                    err_msg = err.get("message") or (str(err_details) if err_details else None) or response.text
                else:
                    err_msg = str(err) or response.text
                print(f"❌ [BEFIANA SMSko ERROR] Code {response.status_code} : {err_msg}")
                return {
                    "success": False,
                    "simulated": False,
                    "recipient": norm_phone,
                    "provider": "befiana (SMSko)",
                    "error": err_msg,
                    "status_code": response.status_code,
                }
        except Exception as e:
            return {
                "success": False,
                "simulated": False,
                "recipient": norm_phone,
                "provider": "befiana (SMSko)",
                "error": f"Erreur réseau vers Befiana Cloud SMSko : {e}",
            }

    @classmethod
    def _send_mapi_sms(cls, cfg: dict, recipient: str, msg_text: str) -> dict:
        """
        Envoi alternatif via mapi.mg.
        """
        norm_phone = cls.normalize_phone_local(recipient)
        if not norm_phone or len(norm_phone) != 10:
            raise ValueError(f"Numéro de téléphone malgache invalide ({recipient}). Format attendu : 034xxxxxxx")

        def _dispatch(token_val: str):
            send_url = f"{cfg['mapi_url']}/msg/send"
            headers = {
                "Authorization": token_val,
                "Accept": "application/json",
            }
            files = {
                "Recipient": (None, norm_phone),
                "Message": (None, msg_text),
                "Channel": (None, "sms"),
                "dryRun": (None, "false"),
            }
            return requests.post(send_url, files=files, headers=headers, timeout=15)

        token = cls._authenticate_mapi(cfg)
        response = _dispatch(token)

        if response.status_code == 401:
            token = cls._authenticate_mapi(cfg, force_refresh=True)
            response = _dispatch(token)

        try:
            res_json = response.json()
        except Exception:
            res_json = {"raw": response.text}

        is_ok = response.status_code in (200, 201) and (
            res_json.get("status") is True or "id" in res_json or res_json.get("success") is True
        )

        if is_ok:
            return {
                "success": True,
                "simulated": False,
                "recipient": norm_phone,
                "provider": "mapi.mg",
                "response": res_json,
                "message_id": res_json.get("id") or res_json.get("message_id"),
            }
        else:
            err_msg = res_json.get("result") or res_json.get("message") or res_json.get("error") or response.text
            return {
                "success": False,
                "simulated": False,
                "recipient": norm_phone,
                "provider": "mapi.mg",
                "error": err_msg,
                "status_code": response.status_code,
            }

    @classmethod
    def send_sms(cls, recipient: str, message: str) -> dict:
        """
        Envoie un SMS à un agriculteur via la passerelle configurée (Befiana Cloud SMSko par défaut).
        """
        if not message or not message.strip():
            raise ValueError("Le message SMS ne peut pas être vide.")

        cfg = cls.get_api_config()
        msg_text = message.strip()
        provider = cfg["provider"]

        # Numéro au format adéquat
        norm_phone = (
            cls.normalize_phone_e164(recipient)
            if provider == "befiana"
            else cls.normalize_phone_local(recipient)
        )

        if not norm_phone:
            raise ValueError(
                f"Numéro de téléphone malgache invalide ({recipient}). "
                f"Format attendu : 034xxxxxxx, 032xxxxxxx, 033xxxxxxx ou +2613xxxxxxx."
            )

        # MODE SIMULATION
        if cfg["is_simulation"]:
            sim_id = f"sim_{provider}_{uuid.uuid4().hex[:8]}"
            print("=" * 64)
            print(f"📱 [SMS SIMULATION - {provider.upper()}] Envoi de SMS (Passerelle Madagascar)")
            print(f"👉 Destinataire : {norm_phone} (Origine: {recipient})")
            print(f"👉 Message ({len(msg_text)} car.) : {msg_text}")
            print(f"👉 ID Message   : {sim_id}")
            print("=" * 64)
            return {
                "success": True,
                "simulated": True,
                "message_id": sim_id,
                "recipient": norm_phone,
                "message": msg_text,
                "provider": f"{provider} (simulation)",
                "status": "delivered_simulated",
            }

        # ENVOI RÉEL VIA LE FOURNISSEUR ACTIF
        if provider == "befiana":
            return cls._send_befiana_sms(cfg, recipient, msg_text)
        elif provider == "mapi":
            return cls._send_mapi_sms(cfg, recipient, msg_text)
        else:
            # Essai par défaut avec Befiana
            return cls._send_befiana_sms(cfg, recipient, msg_text)

    @classmethod
    def send_bulk_sms(cls, recipients: list, message: str) -> dict:
        """
        Envoie un même SMS d'alerte à une liste d'agriculteurs.
        """
        cfg = cls.get_api_config()
        results = []
        sent_count = 0
        failed_count = 0

        unique_phones = []
        seen = set()
        for r in recipients:
            n = (
                cls.normalize_phone_e164(r)
                if cfg["provider"] == "befiana"
                else cls.normalize_phone_local(r)
            )
            if n and n not in seen:
                seen.add(n)
                unique_phones.append((r, n))

        for original, norm in unique_phones:
            res = cls.send_sms(norm, message)
            results.append(res)
            if res.get("success"):
                sent_count += 1
            else:
                failed_count += 1

        return {
            "total": len(unique_phones),
            "sent": sent_count,
            "failed": failed_count,
            "provider": f"{cfg['provider']} (SMSko)" if cfg['provider'] == "befiana" else cfg['provider'],
            "results": results,
        }

    @classmethod
    def format_fire_alert_sms(
        cls,
        farmer_name: str = None,
        parcel_name: str = None,
        distance_m: float = None,
        coop_name: str = "SmartSaha",
        detected_at = None
    ) -> str:
        """
        Formate un SMS d'alerte incendie concis (< 160 caractères)
        adapté aux téléphones mobiles basiques des agriculteurs.
        """
        from datetime import datetime
        dist_str = f"{int(distance_m)}m" if distance_m is not None else "proche"
        p_name = f" [{parcel_name}]" if parcel_name else ""
        name_str = f"{farmer_name}, " if farmer_name else ""

        date_str = ""
        if detected_at:
            try:
                if isinstance(detected_at, str):
                    dt = datetime.fromisoformat(detected_at.replace("Z", "+00:00"))
                elif isinstance(detected_at, datetime):
                    dt = detected_at
                else:
                    dt = None
                if dt:
                    date_str = f" detecte le {dt.strftime('%d/%m a %Hh%M')}"
            except Exception:
                date_str = ""

        # SMS clair, concis et actionnable
        msg = f"ALERTE FEU {coop_name}: {name_str}foyer actif{date_str} a {dist_str} de votre parcelle{p_name}. Verifiez d'urgence vos coupe-feux."

        # Tronquer à 160 caractères max pour rester dans 1 seul SMS standard
        if len(msg) > 160:
            msg = msg[:157] + "..."

        return msg
