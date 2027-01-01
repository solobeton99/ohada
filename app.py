from __future__ import annotations

import json
import os
import re
import calendar
from datetime import date, datetime, timedelta
from io import BytesIO, StringIO
from pathlib import Path
import secrets

from flask import Flask, Response, flash, jsonify, redirect, render_template, request, url_for
from flask_login import (
    LoginManager,
    UserMixin,
    current_user,
    login_required,
    login_user,
    logout_user,
)
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import func, inspect, text
from sqlalchemy.dialects.mysql import LONGBLOB
from sqlalchemy.engine import URL
from werkzeug.security import check_password_hash, generate_password_hash

try:
    from dotenv import load_dotenv
    load_dotenv(dotenv_path=os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except Exception:  # pragma: no cover
    pass

class _LazyPandas:
    """Pandas pèse une centaine de Mo en mémoire : il n'est chargé que lorsqu'un fichier est réellement analysé,
    pour ménager l'hébergement partagé."""

    def __getattr__(self, name):
        import pandas
        return getattr(pandas, name)


pd = _LazyPandas()

try:
    from pypdf import PdfReader
except Exception:  # pragma: no cover
    PdfReader = None

try:
    import requests
except Exception:  # pragma: no cover
    requests = None

basedir = os.path.abspath(os.path.dirname(__file__))

OHADA_COUNTRIES = [
    "Bénin",
    "Burkina Faso",
    "Cameroun",
    "République centrafricaine",
    "Tchad",
    "Comores",
    "République du Congo",
    "République démocratique du Congo",
    "Côte d’Ivoire",
    "Gabon",
    "Guinée-Bissau",
    "Guinée équatoriale",
    "Mali",
    "Niger",
    "Sénégal",
    "Togo",
]


db = SQLAlchemy()
login_manager = LoginManager()
login_manager.login_view = "login"

# Single source of truth for the SYSCOHADA chart of accounts used to seed new
# companies. Tuple layout: (code, name, account_class, account_type, normal_balance, description)
SYSCOHADA_DEFAULT_ACCOUNTS = [
    ("101", "Capital social", "equity", "equity", "credit", "Classe 1 - Capital apporté par les associés"),
    ("106", "Réserves", "equity", "equity", "credit", "Classe 1 - Réserves constituées sur les résultats antérieurs"),
    ("401", "Fournisseurs", "liability", "current_liability", "credit", "Classe 4 - Dettes fournisseurs d'exploitation"),
    ("411", "Clients", "asset", "receivable", "debit", "Classe 4 - Créances clients sur factures"),
    ("4431", "État, TVA facturée", "liability", "tax", "credit", "Classe 4 - TVA collectée sur les ventes, due à l'État"),
    ("4452", "État, TVA récupérable", "asset", "tax_recoverable", "debit", "Classe 4 - TVA déductible sur achats, récupérable auprès de l'État"),
    ("521", "Banques", "asset", "bank", "debit", "Classe 5 - Solde des comptes bancaires"),
    ("571", "Caisse", "asset", "cash", "debit", "Classe 5 - Liquidités disponibles en caisse"),
    ("601", "Achats de marchandises", "expense", "cost_of_sales", "debit", "Classe 6 - Achats de marchandises destinées à la revente"),
    ("622", "Services extérieurs", "expense", "operating_expense", "debit", "Classe 6 - Charges d'exploitation (locations, entretien, etc.)"),
    ("701", "Ventes de marchandises", "income", "revenue", "credit", "Classe 7 - Chiffre d'affaires sur ventes de marchandises"),
    ("706", "Services vendus", "income", "revenue", "credit", "Classe 7 - Chiffre d'affaires sur prestations de services"),
]

DEFAULT_JOURNALS = [
    ("SALES", "Journal des ventes", "Factures clients et ventes au comptant"),
    ("PURCH", "Journal des achats", "Fournisseurs et charges"),
    ("CASH", "Journal de caisse", "Encaissements et décaissements en espèces"),
    ("BANK", "Journal de banque", "Mouvements bancaires"),
    ("GEN", "Journal général", "Ajustements et affectations générales"),
]

# Per-page help content for the floating "?" button on authenticated pages,
# keyed by Flask endpoint name. Pages not listed here simply don't get the
# button, rather than showing an unhelpful generic message.
PAGE_HELP_CONTENT = {
    "dashboard": {
        "title": "Comment utiliser le tableau de bord",
        "intro": "Cette page donne une vue d’ensemble de la santé financière de votre société active, mise à jour à chaque écriture comptable.",
        "points": [
            ("Plan d’abonnement", "votre plan actif, le nombre de sociétés utilisées sur votre quota, et les modules inclus."),
            ("Revenus / Dépenses / Marge nette", "totaux calculés à partir de vos écritures validées (comptes de classe 6 et 7)."),
            ("Factures", "nombre total de factures et combien sont déjà payées."),
            ("Écritures comptables récentes", "les 5 dernières écritures validées ; cliquez sur « Tout afficher » pour la liste complète."),
            ("Actions rapides", "raccourcis vers vos clients, fournisseurs, solde bancaire, factures brouillon et plan comptable."),
            ("Graphiques", "tendance revenus/dépenses sur 12 mois et répartition des factures par statut — téléchargeables en PNG."),
            ("Sélecteur de société", "en haut de la page, changez de société active si vous en gérez plusieurs (plan Standard ou Premium)."),
        ],
    },
    "accounts": {
        "title": "Comment utiliser le plan comptable",
        "intro": "La liste des comptes SYSCOHADA de votre société, utilisés pour classer chaque écriture.",
        "points": [
            ("Colonnes", "code et nom du compte, sa classe OHADA (actif, passif, charge, produit, capitaux propres) et son sens normal (débit ou crédit)."),
            ("Ajouter un compte", "créez un compte supplémentaire si le plan par défaut ne couvre pas un besoin spécifique à votre activité."),
            ("Ces comptes", "sont ceux que vous retrouvez dans le sélecteur de compte lors de la saisie d’une écriture."),
        ],
    },
    "journal_entries": {
        "title": "Comment saisir une écriture comptable",
        "intro": "Chaque écriture doit être équilibrée : le total des débits doit égaler le total des crédits avant de pouvoir la valider.",
        "points": [
            ("Journal", "choisissez le journal correspondant (ventes, achats, caisse, banque ou général)."),
            ("Lignes", "ajoutez au moins deux lignes avec un compte, un montant en débit ou en crédit, et une note optionnelle."),
            ("Totaux", "vérifiez que « Débit » et « Crédit » affichent le même montant avant de cliquer sur « Valider l’écriture »."),
            ("Écritures publiées", "la liste en bas de page montre toutes les écritures déjà enregistrées pour cette société."),
            ("Exporter CSV", "téléchargez l’intégralité de vos écritures pour les rouvrir dans un tableur."),
        ],
    },
    "reports": {
        "title": "Comment lire les rapports financiers",
        "intro": "Une synthèse de la santé financière de votre société à l’instant présent.",
        "points": [
            ("Indicateurs de santé financière", "trésorerie, TVA à payer, capital de travail, marge nette et totaux revenus/dépenses."),
            ("État synthétique", "le solde actuel de chaque compte principal."),
            ("Balance de vérification", "la liste complète de tous vos comptes avec leur classe, leur type et leur solde — utile pour un contrôle avant clôture."),
            ("Exporter CSV", "téléchargez les indicateurs clés pour les partager ou les archiver."),
        ],
    },
    "financial_statements": {
        "title": "Comment lire les états financiers OHADA",
        "intro": "Le bilan, le compte de résultat, le tableau de flux de trésorerie et le TAFIRE de votre société, générés directement depuis vos écritures.",
        "points": [
            ("Bilan", "actifs à gauche, passifs et capitaux propres à droite — les deux totaux doivent s’équilibrer."),
            ("Compte de résultat", "produits moins charges, pour obtenir votre résultat net de la période."),
            ("Flux de trésorerie", "votre trésorerie disponible et les flux nets générés par l’activité."),
            ("TAFIRE", "réconcilie les ressources et emplois durables avec la variation de trésorerie observée."),
            ("Checklist de clôture mensuelle", "vérifiez que chaque étape est bien « OK » avant de considérer le mois clôturé."),
            ("Exporter en PDF", "générez un document imprimable de l’ensemble des états financiers."),
        ],
    },
    "banking": {
        "title": "Comment utiliser la trésorerie et les banques",
        "intro": "Le suivi de vos comptes bancaires et de leurs mouvements.",
        "points": [
            ("Comptes bancaires", "la liste de vos comptes actifs, avec leur solde et leur statut de rapprochement."),
            ("Ajouter un compte bancaire", "enregistrez un nouveau compte avec son solde d’ouverture."),
            ("Mouvements de trésorerie récents", "les 20 derniers mouvements, débit ou crédit, avec leur contrepartie."),
            ("Exporter CSV", "téléchargez l’historique complet des mouvements pour rapprochement externe."),
        ],
    },
    "invoices": {
        "title": "Comment gérer vos factures",
        "intro": "Créez et suivez vos factures clients, de l’émission au paiement.",
        "points": [
            ("Créer une facture", "sélectionnez le client, indiquez le numéro, les dates et le montant total."),
            ("Filtrer", "recherchez par numéro ou client, ou filtrez par statut et période."),
            ("Statut", "brouillon, en attente, payée ou en retard — mis à jour au fil de vos écritures de règlement."),
            ("PDF", "téléchargez chaque facture individuellement au format PDF pour l’envoyer à votre client."),
            ("Exporter CSV", "téléchargez la liste complète des factures pour votre comptabilité."),
        ],
    },
    "customers": {
        "title": "Comment gérer vos clients",
        "intro": "Votre annuaire clients, utilisé pour la facturation et le suivi des créances.",
        "points": [
            ("Ajouter un client", "enregistrez un nouveau client avec ses coordonnées."),
            ("Rechercher", "filtrez par nom, email ou téléphone."),
            ("Exporter CSV", "téléchargez l’annuaire complet pour l’utiliser ailleurs."),
        ],
    },
    "suppliers": {
        "title": "Comment gérer vos fournisseurs",
        "intro": "Votre annuaire fournisseurs, utilisé pour vos achats et charges.",
        "points": [
            ("Ajouter un fournisseur", "enregistrez un nouveau fournisseur avec son contact et ses coordonnées."),
            ("Rechercher", "filtrez par nom, contact ou email."),
            ("Exporter CSV", "téléchargez l’annuaire complet pour l’utiliser ailleurs."),
        ],
    },
    "analytics_dashboard": {
        "title": "Comment utiliser Analyses & IA",
        "intro": "Des indicateurs calculés directement depuis vos écritures, sans import nécessaire.",
        "points": [
            ("Analyse comptable", "revenus, dépenses, résultat net et autonomie de trésorerie (combien de mois votre trésorerie couvre vos dépenses moyennes)."),
            ("Revenus vs dépenses", "la tendance sur 12 mois, identique à celle du tableau de bord."),
            ("Clients avec créances en attente", "vos plus gros montants encore dus, pour prioriser vos relances."),
            ("Importer un dataset", "analysez un fichier CSV, Excel, JSON ou PDF externe à votre comptabilité pour en extraire des indicateurs."),
        ],
    },
    "team": {
        "title": "Comment gérer votre équipe",
        "intro": "Invitez des collègues à rejoindre votre société et gérez leurs droits d’accès.",
        "points": [
            ("Membres de la société", "la liste des personnes ayant accès, avec leur rôle."),
            ("Inviter un collègue", "envoyez une invitation par email avec un rôle (membre, lecture seule ou administrateur)."),
            ("Approuver / Retirer", "validez une demande d’accès en attente ou retirez un membre existant."),
            ("Changer le rôle", "ajustez les droits d’un membre à tout moment."),
        ],
    },
    "companies": {
        "title": "Comment gérer vos sociétés",
        "intro": "Si votre plan le permet, vous pouvez gérer plusieurs sociétés depuis un seul compte.",
        "points": [
            ("Basculer", "cliquez sur une société pour la rendre active — toutes les pages afficheront alors ses données."),
            ("Ajouter une société", "créez une nouvelle société si votre plan dispose de quota disponible."),
        ],
    },
    "admin_newsletter_subscribers": {
        "title": "Comment gérer les abonnés à la newsletter",
        "intro": "Chaque nouvel utilisateur est abonné par défaut. La désinscription est toujours réversible depuis cette page.",
        "points": [
            ("Ajouter un abonné", "inscrivez manuellement une adresse e-mail, par exemple pour un prospect."),
            ("Désabonner / Réabonner", "bascule le statut sans supprimer l'historique."),
            ("Supprimer", "retire définitivement l'abonné et son historique de livraison — à utiliser pour une demande de suppression de données."),
            ("Exporter CSV", "téléchargez la liste complète pour l'utiliser ailleurs."),
        ],
    },
    "admin_newsletter_campaigns": {
        "title": "Comment gérer les campagnes newsletter",
        "intro": "Créez, programmez et suivez l'envoi de vos newsletters.",
        "points": [
            ("Nouvelle newsletter", "rédigez un brouillon avec l'éditeur de texte enrichi."),
            ("Aperçu", "voit exactement ce que recevront vos abonnés, avec le lien de désinscription."),
            ("Programmer", "choisissez une date, une heure et un fuseau horaire — la tâche planifiée l'enverra automatiquement."),
            ("Envoyer maintenant", "déclenche l'envoi immédiat à tous les abonnés actifs."),
            ("Journal d'envoi", "détail des livraisons réussies et échouées pour une newsletter déjà envoyée."),
        ],
    },
    "admin_cron_jobs": {
        "title": "Comment fonctionnent les tâches planifiées",
        "intro": "La tâche « Newsletter » recherche les campagnes programmées dont l'heure est arrivée et les envoie automatiquement.",
        "points": [
            ("Planification", "la plateforme d'hébergement déclenche l'appel à intervalle régulier."),
            ("Exécuter maintenant", "lance la même logique immédiatement, utile pour tester sans attendre le prochain cycle."),
            ("Historique", "les 10 dernières exécutions, avec leur statut et un résumé des envois."),
        ],
    },
}

# Maps legacy (pre-SYSCOHADA) demo account codes to their SYSCOHADA replacement
# code, so existing companies seeded by an older version of the app can be
# migrated in place without breaking journal entry foreign keys.
LEGACY_ACCOUNT_CODE_MIGRATION = {
    "3010": "101",
    "1010": "571",
    "1060": "521",
    "1210": "411",
    "2010": "401",
    "2210": "4431",
    "4010": "701",
    "6010": "601",
    "6210": "622",
}


class MembershipPlan(db.Model):
    __tablename__ = "membership_plans"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(60), nullable=False, unique=True)
    display_name = db.Column(db.String(80), default="")
    price_monthly = db.Column(db.Float, default=0.0)
    price_yearly = db.Column(db.Float, default=0.0)
    max_companies = db.Column(db.Integer, default=1)
    modules_json = db.Column(db.Text, default='["accounting", "dashboard"]')
    payment_link = db.Column(db.String(500), default="")
    is_default = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    users = db.relationship("User", back_populates="membership_plan")


class AppSetting(db.Model):
    __tablename__ = "app_settings"

    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(120), unique=True, nullable=False)
    value = db.Column(db.Text, default="")
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class User(UserMixin, db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(160), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(40), default="admin")
    country = db.Column(db.String(60), default="CI")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    membership_plan_id = db.Column(db.Integer, db.ForeignKey("membership_plans.id"), nullable=True, default=None)
    # Site-wide SaaS admin (SMTP/API credentials, pricing, payment links) —
    # deliberately separate from `role`, which is only ever "admin" of the
    # user's own company and must never imply platform-level access.
    is_platform_admin = db.Column(db.Boolean, default=False, nullable=False)

    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), nullable=True)
    company = db.relationship("Company", back_populates="users", foreign_keys=[company_id])
    memberships = db.relationship("UserCompany", back_populates="user", cascade="all, delete-orphan")
    membership_plan = db.relationship("MembershipPlan", back_populates="users")

    def set_password(self, raw_password: str) -> None:
        self.password_hash = generate_password_hash(raw_password)

    def check_password(self, raw_password: str) -> bool:
        return check_password_hash(self.password_hash, raw_password)


class UserCompany(db.Model):
    __tablename__ = "user_companies"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), nullable=False)
    role = db.Column(db.String(40), default="admin")
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    user = db.relationship("User", back_populates="memberships")
    company = db.relationship("Company", back_populates="member_links")

    __table_args__ = (db.UniqueConstraint("user_id", "company_id", name="uq_user_company"),)


class CompanyInvitation(db.Model):
    __tablename__ = "company_invitations"

    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(160), nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), nullable=False)
    role = db.Column(db.String(40), default="member")
    invited_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    token = db.Column(db.String(64), unique=True, nullable=False)
    status = db.Column(db.String(40), default="pending")  # pending/accepted/expired/revoked
    invited_at = db.Column(db.DateTime, default=datetime.utcnow)
    expires_at = db.Column(db.DateTime, nullable=True)
    accepted_at = db.Column(db.DateTime, nullable=True)

    company = db.relationship("Company", backref="invitations")


class Company(db.Model):
    __tablename__ = "companies"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(180), nullable=False)
    tax_id = db.Column(db.String(80), default="")
    address = db.Column(db.String(255), default="")
    currency = db.Column(db.String(10), default="XOF")
    country = db.Column(db.String(60), default="CI")
    ohada_version = db.Column(db.String(40), default="SYSCOHADA")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    users = db.relationship("User", back_populates="company", foreign_keys="User.company_id")
    member_links = db.relationship("UserCompany", back_populates="company", cascade="all, delete-orphan")
    accounts = db.relationship("Account", back_populates="company", cascade="all, delete-orphan")
    journals = db.relationship("Journal", back_populates="company", cascade="all, delete-orphan")
    customers = db.relationship("Customer", back_populates="company", cascade="all, delete-orphan")
    suppliers = db.relationship("Supplier", back_populates="company", cascade="all, delete-orphan")
    invoices = db.relationship("Invoice", back_populates="company", cascade="all, delete-orphan")
    entries = db.relationship("JournalEntry", back_populates="company", cascade="all, delete-orphan")
    bank_accounts = db.relationship("BankAccount", back_populates="company", cascade="all, delete-orphan")
    bank_transactions = db.relationship("BankTransaction", back_populates="company", cascade="all, delete-orphan")


class Account(db.Model):
    __tablename__ = "accounts"

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), nullable=False)
    account_code = db.Column(db.String(30), nullable=False)
    account_name = db.Column(db.String(180), nullable=False)
    account_class = db.Column(db.String(60), nullable=False)
    account_type = db.Column(db.String(60), nullable=False)
    parent_account_id = db.Column(db.Integer, db.ForeignKey("accounts.id"), nullable=True)
    normal_balance = db.Column(db.String(20), default="debit")
    active = db.Column(db.Boolean, default=True)
    country = db.Column(db.String(60), default="CI")
    ohada_version = db.Column(db.String(40), default="SYSCOHADA")
    description = db.Column(db.Text, default="")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    company = db.relationship("Company", back_populates="accounts")
    parent_account = db.relationship("Account", remote_side="Account.id", backref="children")

    __table_args__ = (db.UniqueConstraint("company_id", "account_code", name="uq_company_account_code"),)


class Journal(db.Model):
    __tablename__ = "journals"

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), nullable=False)
    code = db.Column(db.String(30), nullable=False)
    name = db.Column(db.String(120), nullable=False)
    description = db.Column(db.Text, default="")
    is_system = db.Column(db.Boolean, default=True)

    company = db.relationship("Company", back_populates="journals")

    __table_args__ = (db.UniqueConstraint("company_id", "code", name="uq_company_journal_code"),)


class JournalEntry(db.Model):
    __tablename__ = "journal_entries"

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), nullable=False)
    journal_id = db.Column(db.Integer, db.ForeignKey("journals.id"), nullable=False)
    entry_date = db.Column(db.Date, default=datetime.utcnow)
    reference = db.Column(db.String(80), nullable=False)
    description = db.Column(db.Text, default="")
    document_type = db.Column(db.String(80), default="manual")
    status = db.Column(db.String(20), default="draft")
    created_by = db.Column(db.String(120), default="system")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    posted_at = db.Column(db.DateTime, nullable=True)

    company = db.relationship("Company", back_populates="entries")
    journal = db.relationship("Journal")
    lines = db.relationship("JournalEntryLine", back_populates="entry", cascade="all, delete-orphan")


class JournalEntryLine(db.Model):
    __tablename__ = "journal_entry_lines"

    id = db.Column(db.Integer, primary_key=True)
    entry_id = db.Column(db.Integer, db.ForeignKey("journal_entries.id"), nullable=False)
    account_id = db.Column(db.Integer, db.ForeignKey("accounts.id"), nullable=False)
    debit = db.Column(db.Float, default=0.0)
    credit = db.Column(db.Float, default=0.0)
    currency = db.Column(db.String(10), default="XOF")
    exchange_rate = db.Column(db.Float, default=1.0)
    narration = db.Column(db.Text, default="")

    entry = db.relationship("JournalEntry", back_populates="lines")
    account = db.relationship("Account")


class Customer(db.Model):
    __tablename__ = "customers"

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), nullable=False)
    name = db.Column(db.String(180), nullable=False)
    email = db.Column(db.String(180), default="")
    phone = db.Column(db.String(80), default="")
    address = db.Column(db.String(255), default="")
    tax_id = db.Column(db.String(80), default="")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    company = db.relationship("Company", back_populates="customers")


class Supplier(db.Model):
    __tablename__ = "suppliers"

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), nullable=False)
    name = db.Column(db.String(180), nullable=False)
    contact_person = db.Column(db.String(120), default="")
    email = db.Column(db.String(180), default="")
    phone = db.Column(db.String(80), default="")
    address = db.Column(db.String(255), default="")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    company = db.relationship("Company", back_populates="suppliers")


class Product(db.Model):
    __tablename__ = "products"

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), nullable=False)
    name = db.Column(db.String(180), nullable=False)
    sku = db.Column(db.String(80), default="")
    unit_price = db.Column(db.Float, default=0)
    tax_rate = db.Column(db.Float, default=0)
    description = db.Column(db.Text, default="")


class Invoice(db.Model):
    __tablename__ = "invoices"

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), nullable=False)
    customer_id = db.Column(db.Integer, db.ForeignKey("customers.id"), nullable=False)
    invoice_number = db.Column(db.String(80), nullable=False)
    issue_date = db.Column(db.Date, default=datetime.utcnow)
    due_date = db.Column(db.Date, default=datetime.utcnow)
    total_amount = db.Column(db.Float, default=0.0)
    status = db.Column(db.String(30), default="draft")
    invoice_type = db.Column(db.String(40), default="invoice")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    company = db.relationship("Company", back_populates="invoices")
    customer = db.relationship("Customer")
    items = db.relationship("InvoiceItem", back_populates="invoice", cascade="all, delete-orphan")


class InvoiceItem(db.Model):
    __tablename__ = "invoice_items"

    id = db.Column(db.Integer, primary_key=True)
    invoice_id = db.Column(db.Integer, db.ForeignKey("invoices.id"), nullable=False)
    description = db.Column(db.String(220), nullable=False)
    quantity = db.Column(db.Float, default=1.0)
    unit_price = db.Column(db.Float, default=0.0)
    tax_rate = db.Column(db.Float, default=0.0)

    invoice = db.relationship("Invoice", back_populates="items")


class Payment(db.Model):
    __tablename__ = "payments"

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), nullable=False)
    invoice_id = db.Column(db.Integer, db.ForeignKey("invoices.id"), nullable=True)
    customer_id = db.Column(db.Integer, db.ForeignKey("customers.id"), nullable=True)
    amount = db.Column(db.Float, default=0.0)
    payment_date = db.Column(db.Date, default=datetime.utcnow)
    payment_method = db.Column(db.String(60), default="bank")
    note = db.Column(db.Text, default="")


class BankAccount(db.Model):
    __tablename__ = "bank_accounts"

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), nullable=False)
    name = db.Column(db.String(180), nullable=False)
    bank_name = db.Column(db.String(180), default="")
    account_number = db.Column(db.String(80), default="")
    account_type = db.Column(db.String(40), default="bank")
    currency = db.Column(db.String(10), default="XOF")
    opening_balance = db.Column(db.Float, default=0.0)
    current_balance = db.Column(db.Float, default=0.0)
    is_active = db.Column(db.Boolean, default=True)
    last_reconciled_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    company = db.relationship("Company", back_populates="bank_accounts")
    transactions = db.relationship("BankTransaction", back_populates="bank_account", cascade="all, delete-orphan")


class BankTransaction(db.Model):
    __tablename__ = "bank_transactions"

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), nullable=False)
    bank_account_id = db.Column(db.Integer, db.ForeignKey("bank_accounts.id"), nullable=False)
    transaction_date = db.Column(db.Date, default=datetime.utcnow)
    reference = db.Column(db.String(80), default="")
    description = db.Column(db.Text, default="")
    amount = db.Column(db.Float, default=0.0)
    transaction_type = db.Column(db.String(20), default="credit")
    counterparty = db.Column(db.String(180), default="")
    is_reconciled = db.Column(db.Boolean, default=False)
    reconciled_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    company = db.relationship("Company", back_populates="bank_transactions")
    bank_account = db.relationship("BankAccount", back_populates="transactions")


class TaxRule(db.Model):
    __tablename__ = "tax_rules"

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), nullable=False)
    code = db.Column(db.String(40), nullable=False)
    name = db.Column(db.String(180), nullable=False)
    rate = db.Column(db.Float, default=0.0)
    country = db.Column(db.String(60), default="CI")
    source_reference = db.Column(db.String(220), default="")


class DataUpload(db.Model):
    __tablename__ = "data_uploads"

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), nullable=False)
    original_name = db.Column(db.String(255), nullable=False)
    saved_name = db.Column(db.String(255), nullable=False)
    file_type = db.Column(db.String(30), nullable=False)
    file_size = db.Column(db.Integer, default=0)
    # Raw file bytes stored in the DB rather than on local disk, so uploads
    # survive on hosts with an ephemeral/read-only filesystem (e.g. Vercel
    # serverless functions). LONGBLOB on MySQL (up to 4GB); plain BLOB on
    # SQLite for local dev/tests.
    file_data = db.Column(db.LargeBinary().with_variant(LONGBLOB, "mysql"), nullable=True)
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow)
    status = db.Column(db.String(40), default="processed")
    row_count = db.Column(db.Integer, default=0)
    column_count = db.Column(db.Integer, default=0)
    profile_json = db.Column(db.Text, default='{}')
    insights_json = db.Column(db.Text, default='[]')
    dashboard_json = db.Column(db.Text, default='{}')
    forecast_json = db.Column(db.Text, default='{}')
    summary_json = db.Column(db.Text, default='{}')

    company = db.relationship("Company", backref="data_uploads")


class ContactMessage(db.Model):
    __tablename__ = "contact_messages"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(180), nullable=False)
    email = db.Column(db.String(180), nullable=False)
    company_name = db.Column(db.String(180), default="")
    message = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    emailed = db.Column(db.Boolean, default=False)


class NewsletterSubscriber(db.Model):
    __tablename__ = "newsletter_subscribers"

    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(180), unique=True, nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    status = db.Column(db.String(20), default="subscribed")  # subscribed | unsubscribed
    source = db.Column(db.String(40), default="homepage")  # homepage | registration | admin
    subscribed_at = db.Column(db.DateTime, default=datetime.utcnow)
    unsubscribed_at = db.Column(db.DateTime, nullable=True)
    unsubscribe_token = db.Column(db.String(64), unique=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    user = db.relationship("User")


class Newsletter(db.Model):
    __tablename__ = "newsletters"

    id = db.Column(db.Integer, primary_key=True)
    subject = db.Column(db.String(255), nullable=False)
    content = db.Column(db.Text, nullable=False, default="")  # HTML body
    status = db.Column(db.String(20), default="draft")  # draft|scheduled|sending|sent|failed
    scheduled_at = db.Column(db.DateTime, nullable=True)  # stored in UTC
    timezone = db.Column(db.String(60), default="UTC")
    sent_at = db.Column(db.DateTime, nullable=True)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    error_message = db.Column(db.Text, default="")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    author = db.relationship("User")
    deliveries = db.relationship("NewsletterDelivery", back_populates="newsletter", cascade="all, delete-orphan")


class NewsletterDelivery(db.Model):
    __tablename__ = "newsletter_deliveries"

    id = db.Column(db.Integer, primary_key=True)
    newsletter_id = db.Column(db.Integer, db.ForeignKey("newsletters.id"), nullable=False)
    subscriber_id = db.Column(db.Integer, db.ForeignKey("newsletter_subscribers.id"), nullable=False)
    status = db.Column(db.String(20), default="pending")  # pending|sent|failed
    error_message = db.Column(db.Text, default="")
    sent_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    newsletter = db.relationship("Newsletter", back_populates="deliveries")
    subscriber = db.relationship("NewsletterSubscriber")

    __table_args__ = (db.UniqueConstraint("newsletter_id", "subscriber_id", name="uq_newsletter_subscriber_delivery"),)


class CronJobRun(db.Model):
    __tablename__ = "cron_job_runs"

    id = db.Column(db.Integer, primary_key=True)
    job_name = db.Column(db.String(80), nullable=False)
    status = db.Column(db.String(20), default="success")  # success|failed
    detail = db.Column(db.Text, default="")
    started_at = db.Column(db.DateTime, default=datetime.utcnow)
    finished_at = db.Column(db.DateTime, nullable=True)


def ensure_schema_compatibility() -> None:
    """Add columns introduced after the initial schema, for databases created
    by an older version of the app. Uses SQLAlchemy's inspector rather than
    SQLite's PRAGMA so this works the same on SQLite, MySQL/MariaDB, and
    Postgres."""
    inspector = inspect(db.engine)
    with db.engine.begin() as conn:
        if "users" in inspector.get_table_names():
            existing = {col["name"] for col in inspector.get_columns("users")}
            if "membership_plan_id" not in existing:
                conn.execute(text("ALTER TABLE users ADD COLUMN membership_plan_id INTEGER"))
            if "is_platform_admin" not in existing:
                conn.execute(text("ALTER TABLE users ADD COLUMN is_platform_admin BOOLEAN DEFAULT 0"))
                # Every self-service signup previously got role="admin", which
                # a bug conflated with site-wide admin access. Restrict that
                # access back down to the seeded system account only.
                conn.execute(text("UPDATE users SET is_platform_admin = 1 WHERE email = 'admin@ohada.local'"))

        if "membership_plans" in inspector.get_table_names():
            existing_plan_columns = {col["name"] for col in inspector.get_columns("membership_plans")}
            if "payment_link" not in existing_plan_columns:
                conn.execute(text("ALTER TABLE membership_plans ADD COLUMN payment_link VARCHAR(500) DEFAULT ''"))

        if "data_uploads" in inspector.get_table_names():
            existing_upload_columns = {col["name"] for col in inspector.get_columns("data_uploads")}
            if "file_data" not in existing_upload_columns:
                blob_type = "LONGBLOB" if db.engine.dialect.name == "mysql" else "BLOB"
                conn.execute(text(f"ALTER TABLE data_uploads ADD COLUMN file_data {blob_type}"))


def get_database_uri() -> str:
    """Build the SQLAlchemy database URI. An explicit DATABASE_URL always
    wins (this is how tests force an isolated SQLite file even when a real
    DB_HOST is configured via .env — never reorder this check below the
    DB_* branch, or tests can silently start hitting a real database).
    Otherwise, discrete DB_* env vars are preferred (built via
    SQLAlchemy's URL.create so special characters in the password are
    escaped correctly — hand-formatting a URL string breaks on passwords
    containing '@', ':', '/', etc.). Falls back to the local SQLite file
    for development."""
    if os.getenv("DATABASE_URL"):
        return os.getenv("DATABASE_URL")
    if os.getenv("DB_HOST") and os.getenv("DB_USER") and os.getenv("DB_NAME"):
        return URL.create(
            drivername=os.getenv("DB_DRIVER", "mysql+pymysql"),
            username=os.getenv("DB_USER"),
            password=os.getenv("DB_PASSWORD", ""),
            host=os.getenv("DB_HOST"),
            port=int(os.getenv("DB_PORT", "3306")),
            database=os.getenv("DB_NAME"),
        ).render_as_string(hide_password=False)
    return f"sqlite:///{os.path.join(basedir, 'ohada_app.db')}"


def create_app() -> Flask:
    app = Flask(__name__)
    # Production par défaut : le mode développement (et ses connexions rapides) doit être demandé explicitement.
    app.config["ENV"] = os.getenv("FLASK_ENV", "production")
    app.config["DEBUG"] = os.getenv("FLASK_DEBUG", "0") == "1" and app.config["ENV"] != "production"
    app.config["SECRET_KEY"] = os.getenv("SECRET_KEY") or secrets.token_hex(32)
    app.config["SESSION_COOKIE_HTTPONLY"] = app.config["REMEMBER_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = app.config["REMEMBER_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_SECURE"] = app.config["REMEMBER_COOKIE_SECURE"] = bool(os.getenv("SITE_URL", "").startswith("https://"))
    app.config["SQLALCHEMY_DATABASE_URI"] = get_database_uri()
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    # Serverless functions reuse warm containers (and their connection pool)
    # across invocations. Without pre_ping, a connection the remote MySQL
    # server (or a NAT/firewall in between) silently closed while the
    # container was idle causes the next request to fail with "MySQL server
    # has gone away" instead of transparently reconnecting.
    #
    # pool_size/max_overflow are deliberately tiny: the shared MySQL account
    # has a max_user_connections cap, and each concurrently-warm Lambda
    # container gets its own pool. SQLAlchemy's default (5 + 10 overflow =
    # 15 connections *per container*) blew straight through that cap the
    # moment more than a couple of containers were warm at once, taking the
    # whole site down with "already has more than 'max_user_connections'
    # active connections" on every route. One request is handled at a time
    # per container in this sync Flask app, so 1 (+1 burst) is enough.
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
        "pool_pre_ping": True,
        "pool_recycle": 280,
        "pool_size": 1,
        "max_overflow": 1,
        "pool_timeout": 10,
    }

    db.init_app(app)
    login_manager.init_app(app)

    @login_manager.user_loader
    def load_user(user_id: str):
        return db.session.get(User, int(user_id))

    app.jinja_env.filters["xof"] = format_currency
    app.jinja_env.filters["account_class_label"] = account_class_label
    app.jinja_env.filters["account_type_label"] = account_type_label
    app.jinja_env.filters["normal_balance_label"] = normal_balance_label
    app.jinja_env.filters["status_label"] = status_label
    app.jinja_env.filters["thousands"] = format_thousands
    app.jinja_env.filters["from_json"] = lambda value: json.loads(value) if value else []
    app.jinja_env.filters["module_label"] = module_label

    with app.app_context():
        db.create_all()
        ensure_schema_compatibility()
        seed_data(app)
        migrate_accounts_to_syscohada()
        migrate_journal_names_to_french()
        backfill_newsletter_subscribers()

    return app


def get_default_company() -> Company | None:
    return Company.query.first()


def get_default_membership_plan() -> MembershipPlan | None:
    return MembershipPlan.query.filter_by(is_default=True).first() or MembershipPlan.query.filter_by(name='Free').first()


def get_plan_modules(plan: MembershipPlan | None):
    if not plan:
        return []
    try:
        data = json.loads(plan.modules_json or '[]')
        if isinstance(data, list):
            return data
    except Exception:
        pass
    return []


def format_currency(value) -> str:
    try:
        amount = float(value)
    except (TypeError, ValueError):
        amount = 0.0
    # Non-breaking spaces so "2 450 000 FCFA" never wraps mid-number inside
    # a narrow table cell.
    formatted = f"{amount:,.0f}".replace(",", " ")
    return f"{formatted} FCFA"


def format_thousands(value) -> str:
    """Thousands-separated number without a currency suffix, for generic
    (not necessarily monetary) figures such as uploaded-dataset KPIs."""
    try:
        amount = float(value)
    except (TypeError, ValueError):
        amount = 0.0
    return f"{amount:,.2f}".replace(",", " ")


def status_label(value):
    labels = {
        "posted": "Validée",
        "draft": "Brouillon",
        "paid": "Payée",
        "pending": "En attente",
        "cancelled": "Annulée",
        "overdue": "En retard",
        "processed": "Traité",
    }
    return labels.get(str(value).lower(), str(value or "").strip() or "-")


def module_label(value):
    labels = {
        "accounting": "Comptabilité",
        "dashboard": "Tableau de bord",
        "reports": "Rapports",
        "banking": "Banque",
        "invoices": "Factures",
        "customers": "Clients",
        "suppliers": "Fournisseurs",
        "analytics": "Analyses",
        "ai": "IA",
        "multi_company": "Multi-société",
        "api": "API",
    }
    return labels.get(str(value).lower(), str(value or "").strip() or "-")


def account_class_label(value):
    labels = {
        "asset": "Actif",
        "liability": "Passif",
        "equity": "Capitaux propres",
        "income": "Produit",
        "expense": "Charge",
        "cash": "Trésorerie",
        "bank": "Banques",
        "receivable": "Créances",
        "current_asset": "Actif circulant",
        "current_liability": "Passif circulant",
    }
    return labels.get(str(value).lower(), str(value or "").strip() or "-")


def account_type_label(value):
    labels = {
        "current_asset": "Actif circulant",
        "cash": "Caisse",
        "bank": "Banque",
        "receivable": "Créances clients",
        "current_liability": "Passif circulant",
        "tax": "TVA facturée",
        "tax_recoverable": "TVA récupérable",
        "equity": "Capital",
        "revenue": "Revenu",
        "cost_of_sales": "Achats",
        "operating_expense": "Charges opérationnelles",
    }
    return labels.get(str(value).lower(), str(value or "").strip() or "-")


def normal_balance_label(value):
    labels = {"debit": "Débit", "credit": "Crédit"}
    return labels.get(str(value).lower(), str(value or "").strip() or "-")


def plan_has_module(plan: MembershipPlan | None, module_name: str) -> bool:
    modules = get_plan_modules(plan)
    return module_name in modules


def get_setting(key: str, default: str = "") -> str:
    setting = AppSetting.query.filter_by(key=key).first()
    if setting is None:
        return default
    return setting.value


def set_setting(key: str, value: str) -> None:
    setting = AppSetting.query.filter_by(key=key).first()
    if setting is None:
        setting = AppSetting(key=key, value=str(value))
        db.session.add(setting)
    else:
        setting.value = str(value)
    db.session.commit()


SENDMAIL = "/usr/sbin/sendmail"


def uses_server_mail() -> bool:
    """Sans identifiants SMTP, les e-mails partent directement par la messagerie du serveur cPanel."""
    return not (get_setting("smtp_username", "") and get_setting("smtp_password", "")) and os.access(SENDMAIL, os.X_OK)


def mail_sender() -> str:
    address = get_setting("smtp_from_email", "")
    return address if address and not address.endswith(".local") else "OHADA360 <no-reply@ohada360.com>"


def _smtp_send(msg) -> None:
    """Open an SMTP connection per the Admin Settings and send `msg`. STARTTLS
    is attempted whenever the server offers it — not just when credentials are
    present — because most relays on port 587 (Gmail included) require the
    STARTTLS handshake before accepting *any* command, authenticated or not;
    only trying it when a password was set caused "Must issue a STARTTLS
    command first" for any server that mandates it. Port 465 uses implicit
    TLS instead, so it skips the explicit STARTTLS step."""
    import smtplib
    if uses_server_mail():
        import subprocess
        from email.utils import parseaddr
        subprocess.run([SENDMAIL, "-t", "-i", "-f", parseaddr(msg["From"])[1]], input=msg.as_bytes(), check=True, timeout=20, capture_output=True)
        return
    smtp_host = get_setting("smtp_host", "")
    smtp_port = int(get_setting("smtp_port", "587") or 587)
    smtp_user = get_setting("smtp_username", "")
    smtp_pass = get_setting("smtp_password", "")

    smtp_cls = smtplib.SMTP_SSL if smtp_port == 465 else smtplib.SMTP
    with smtp_cls(smtp_host, smtp_port, timeout=10) as s:
        if smtp_port != 465:
            try:
                s.starttls()
            except smtplib.SMTPNotSupportedError:
                pass
        if smtp_user and smtp_pass:
            s.login(smtp_user, smtp_pass)
        s.send_message(msg)


def send_email(to_email: str, subject: str, body: str) -> bool:
    """Send a plain-text email via the SMTP settings configured in Admin
    Settings. Returns False (never raises) if SMTP isn't configured or the
    send fails, so callers can fall back gracefully."""
    smtp_host = "server" if uses_server_mail() else get_setting("smtp_host", "")
    smtp_from = mail_sender()
    if not (smtp_host and smtp_from and to_email):
        return False
    try:
        from email.message import EmailMessage
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = smtp_from
        msg["To"] = to_email
        msg.set_content(body)
        _smtp_send(msg)
        return True
    except Exception:
        return False


def send_email_multipart(to_email: str, subject: str, text_body: str, html_body: str | None = None) -> tuple[bool, str]:
    """Like send_email, but supports an HTML alternative part (for
    newsletters) and returns (success, error_message) instead of swallowing
    the failure reason, so delivery logs can show why a send failed."""
    smtp_host = "server" if uses_server_mail() else get_setting("smtp_host", "")
    smtp_from = mail_sender()
    if not smtp_host:
        return False, "SMTP non configuré (Réglages du SaaS)."
    if not smtp_from:
        return False, "Aucune adresse d'expédition configurée (Réglages du SaaS)."
    if not to_email:
        return False, "Adresse destinataire manquante."
    try:
        from email.message import EmailMessage
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = smtp_from
        msg["To"] = to_email
        msg.set_content(text_body)
        if html_body:
            msg.add_alternative(html_body, subtype="html")
        _smtp_send(msg)
        return True, ""
    except Exception as exc:
        return False, str(exc)


def generate_unsubscribe_token() -> str:
    return secrets.token_urlsafe(32)


def ensure_newsletter_subscription(email: str, user_id: int | None = None, source: str = "homepage"):
    """Get-or-create a NewsletterSubscriber for this email. Never silently
    resubscribes someone who previously unsubscribed — an explicit opt-out
    must stay respected until the person opts back in themselves. Returns
    (subscriber, created: bool, already_subscribed: bool)."""
    email = (email or "").strip().lower()
    existing = NewsletterSubscriber.query.filter(db.func.lower(NewsletterSubscriber.email) == email).first()
    if existing:
        if user_id and not existing.user_id:
            existing.user_id = user_id
            db.session.commit()
        return existing, False, existing.status == "subscribed"

    subscriber = NewsletterSubscriber(
        email=email,
        user_id=user_id,
        status="subscribed",
        source=source,
        subscribed_at=datetime.utcnow(),
        unsubscribe_token=generate_unsubscribe_token(),
    )
    db.session.add(subscriber)
    db.session.commit()
    return subscriber, True, True


def subscribe_or_reactivate(email: str, source: str = "homepage", user_id: int | None = None):
    """Explicit opt-in path (homepage form, admin manual add). Unlike
    ensure_newsletter_subscription, a person filling out the subscribe form
    themselves IS fresh consent, so this reactivates a prior unsubscribe.
    Returns (subscriber, created: bool, reactivated: bool)."""
    email = (email or "").strip().lower()
    existing = NewsletterSubscriber.query.filter(db.func.lower(NewsletterSubscriber.email) == email).first()
    if existing:
        reactivated = existing.status != "subscribed"
        if reactivated:
            existing.status = "subscribed"
            existing.subscribed_at = datetime.utcnow()
            existing.unsubscribed_at = None
        if user_id and not existing.user_id:
            existing.user_id = user_id
        db.session.commit()
        return existing, False, reactivated

    subscriber = NewsletterSubscriber(
        email=email,
        user_id=user_id,
        status="subscribed",
        source=source,
        subscribed_at=datetime.utcnow(),
        unsubscribe_token=generate_unsubscribe_token(),
    )
    db.session.add(subscriber)
    db.session.commit()
    return subscriber, True, False


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def backfill_newsletter_subscribers() -> None:
    """One-time (idempotent) backfill: every existing user who predates the
    newsletter system gets subscribed by default, same as new signups."""
    existing_emails = {e.lower() for (e,) in db.session.query(NewsletterSubscriber.email).all()}
    for user in User.query.all():
        if user.email.lower() in existing_emails:
            continue
        db.session.add(NewsletterSubscriber(
            email=user.email.lower(),
            user_id=user.id,
            status="subscribed",
            source="registration",
            subscribed_at=user.created_at or datetime.utcnow(),
            unsubscribe_token=generate_unsubscribe_token(),
        ))
        existing_emails.add(user.email.lower())
    db.session.commit()


def build_newsletter_html(subject: str, content_html: str, unsubscribe_url: str) -> str:
    """Wrap the composer's HTML content in a minimal email-safe shell with
    sender identification and a required unsubscribe link, per newsletter
    compliance requirements."""
    sender_name = get_setting("smtp_from_email", "OHADA360.com")
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><title>{subject}</title></head>
<body style="margin:0;padding:0;background:#f4f6fb;font-family:Arial,Helvetica,sans-serif;color:#1e293b;">
  <div style="max-width:640px;margin:0 auto;padding:24px;">
    <div style="background:#ffffff;border-radius:12px;padding:32px;">
      {content_html}
    </div>
    <div style="text-align:center;color:#94a3b8;font-size:12px;padding:20px 12px;">
      <p>Envoyé par OHADA360.com &lt;{sender_name}&gt;</p>
      <p><a href="{unsubscribe_url}" style="color:#2d67f6;">Se désinscrire de cette newsletter</a></p>
    </div>
  </div>
</body></html>"""


def build_newsletter_text(content_html: str, unsubscribe_url: str) -> str:
    """Very small HTML→text fallback: strip tags for the plain-text part
    every compliant newsletter must also carry."""
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", content_html, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</p>", "\n\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return f"{text}\n\n---\nSe désinscrire : {unsubscribe_url}"


def process_scheduled_newsletters() -> dict:
    """Core cron logic: find newsletters whose scheduled time has arrived,
    claim them atomically (so two overlapping cron runs can't both process
    the same one), send to every currently-subscribed recipient, and record
    a NewsletterDelivery row per recipient (unique per newsletter+subscriber
    so a re-run never double-sends). Called by both the /cron/newsletters
    endpoint and the admin "Exécuter maintenant" button — one code path."""
    started_at = datetime.utcnow()
    due = Newsletter.query.filter(
        Newsletter.status == "scheduled",
        Newsletter.scheduled_at <= started_at,
    ).all()

    total_sent = 0
    total_failed = 0
    processed_newsletters = 0

    for newsletter in due:
        # Atomic claim: only proceed if we're the one flipping draft->sending.
        # Guards against a second overlapping cron invocation grabbing it too.
        claimed = (
            db.session.query(Newsletter)
            .filter(Newsletter.id == newsletter.id, Newsletter.status == "scheduled")
            .update({"status": "sending"})
        )
        db.session.commit()
        if not claimed:
            continue

        processed_newsletters += 1
        subscribers = NewsletterSubscriber.query.filter_by(status="subscribed").all()
        already_delivered_ids = {
            d.subscriber_id
            for d in NewsletterDelivery.query.filter_by(newsletter_id=newsletter.id).all()
        }

        newsletter_failed = 0
        newsletter_sent = 0
        for subscriber in subscribers:
            if subscriber.id in already_delivered_ids:
                continue
            unsubscribe_url = url_for("newsletter_unsubscribe", token=subscriber.unsubscribe_token, _external=True)
            html_body = build_newsletter_html(newsletter.subject, newsletter.content, unsubscribe_url)
            text_body = build_newsletter_text(newsletter.content, unsubscribe_url)
            ok, error = send_email_multipart(subscriber.email, newsletter.subject, text_body, html_body)
            delivery = NewsletterDelivery(
                newsletter_id=newsletter.id,
                subscriber_id=subscriber.id,
                status="sent" if ok else "failed",
                error_message="" if ok else error,
                sent_at=datetime.utcnow() if ok else None,
            )
            db.session.add(delivery)
            db.session.commit()
            if ok:
                newsletter_sent += 1
                total_sent += 1
            else:
                newsletter_failed += 1
                total_failed += 1

        newsletter.sent_at = datetime.utcnow()
        if newsletter_sent == 0 and newsletter_failed > 0:
            newsletter.status = "failed"
            newsletter.error_message = f"{newsletter_failed} envoi(s) échoué(s), 0 réussi."
        else:
            newsletter.status = "sent"
            if newsletter_failed:
                newsletter.error_message = f"{newsletter_failed} envoi(s) échoué(s) sur {newsletter_sent + newsletter_failed}."
        db.session.commit()

    summary = {
        "processed_newsletters": processed_newsletters,
        "emails_sent": total_sent,
        "emails_failed": total_failed,
    }
    run = CronJobRun(
        job_name="newsletters",
        status="failed" if total_failed and not total_sent and processed_newsletters else "success",
        detail=f"{processed_newsletters} newsletter(s) traitée(s), {total_sent} envoi(s) réussi(s), {total_failed} échec(s).",
        started_at=started_at,
        finished_at=datetime.utcnow(),
    )
    db.session.add(run)
    db.session.commit()
    return summary


def get_user_companies(user):
    if user is None:
        return []
    memberships = UserCompany.query.filter_by(user_id=user.id).order_by(UserCompany.created_at.asc()).all()
    companies = [m.company for m in memberships if m.company]
    if user.company_id and user.company and user.company not in companies:
        companies.append(user.company)
    return companies


def ensure_user_company_membership(user, company, role: str | None = None) -> None:
    """Ensure a UserCompany link exists. If role provided, set it."""
    if user is None or company is None:
        return
    membership = UserCompany.query.filter_by(user_id=user.id, company_id=company.id).first()
    if membership is None:
        membership = UserCompany(user_id=user.id, company_id=company.id, role=role or "member", is_active=True)
        db.session.add(membership)
    else:
        if role is not None:
            membership.role = role
        membership.is_active = True
    if user.company_id is None:
        user.company_id = company.id
    db.session.commit()


# ---- company role helpers and permission checks ----
ROLE_LEVEL = {"readonly": 0, "member": 1, "admin": 2}


def get_user_company_role(user, company):
    """Return the role string for the user in the given company, or None if not a member."""
    if user is None or company is None:
        return None
    # prefer explicit membership link
    membership = UserCompany.query.filter_by(user_id=user.id, company_id=company.id, is_active=True).first()
    if membership:
        return (membership.role or "member").lower()
    # fallback: if user's primary company matches, use user's global role
    if hasattr(user, "company_id") and user.company_id == company.id:
        return (user.role or "admin").lower()
    return None


def ensure_role_at_least(company, min_role: str):
    """If current_user does not have the required role for company, flash and redirect to dashboard.
    Returns True if ok, False if permission denied.
    """
    if not current_user or not current_user.is_authenticated:
        flash("Permission refusée: authentification requise.", "error")
        return False
    role = get_user_company_role(current_user, company)
    if role is None:
        flash("Permission refusée: vous n'êtes pas membre de cette société.", "error")
        return False
    if ROLE_LEVEL.get(role, 0) < ROLE_LEVEL.get(min_role, 0):
        flash("Permission refusée: rôle insuffisant pour cette action.", "error")
        return False
    return True


def require_role_or_abort(company, min_role: str):
    """Utility: check and if not allowed redirect to dashboard and return None to caller."""
    ok = ensure_role_at_least(company, min_role)
    if not ok:
        return redirect(url_for("dashboard"))
    return None


def get_user_company_limit(user):
    plan = user.membership_plan if user and user.membership_plan else get_default_membership_plan()
    if plan is None:
        return 1
    return int(plan.max_companies) if plan.max_companies is not None else 1


def user_can_create_company(user):
    if user is None:
        return False
    limit = get_user_company_limit(user)
    current = len(get_user_companies(user))
    return limit <= 0 or current < limit


def add_default_accounts(company: Company) -> None:
    existing = Account.query.filter_by(company_id=company.id).count()
    if existing:
        return

    for code, name, account_class, account_type, normal_balance, description in SYSCOHADA_DEFAULT_ACCOUNTS:
        account = Account(
            company_id=company.id,
            account_code=code,
            account_name=name,
            account_class=account_class,
            account_type=account_type,
            normal_balance=normal_balance,
            country=company.country,
            ohada_version=company.ohada_version,
            description=description,
        )
        db.session.add(account)
    db.session.commit()


def migrate_accounts_to_syscohada() -> None:
    """Rename any account still using a pre-SYSCOHADA legacy code (from an older
    seed) to its SYSCOHADA equivalent, in place, so existing journal entry
    foreign keys stay valid. Also backfills any new default accounts (e.g.
    Réserves, TVA récupérable) that a legacy company never had. Idempotent."""
    defaults_by_code = {row[0]: row for row in SYSCOHADA_DEFAULT_ACCOUNTS}

    for company in Company.query.all():
        accounts_by_code = {a.account_code: a for a in Account.query.filter_by(company_id=company.id).all()}

        for legacy_code, new_code in LEGACY_ACCOUNT_CODE_MIGRATION.items():
            legacy_account = accounts_by_code.get(legacy_code)
            if legacy_account is None or new_code in accounts_by_code:
                continue
            code, name, account_class, account_type, normal_balance, description = defaults_by_code[new_code]
            legacy_account.account_code = code
            legacy_account.account_name = name
            legacy_account.account_class = account_class
            legacy_account.account_type = account_type
            legacy_account.normal_balance = normal_balance
            legacy_account.description = description
            accounts_by_code.pop(legacy_code, None)
            accounts_by_code[new_code] = legacy_account

        db.session.flush()

        for code, name, account_class, account_type, normal_balance, description in SYSCOHADA_DEFAULT_ACCOUNTS:
            if code in accounts_by_code:
                continue
            account = Account(
                company_id=company.id,
                account_code=code,
                account_name=name,
                account_class=account_class,
                account_type=account_type,
                normal_balance=normal_balance,
                country=company.country,
                ohada_version=company.ohada_version,
                description=description,
            )
            db.session.add(account)
            accounts_by_code[code] = account

    db.session.commit()


def migrate_journal_names_to_french() -> None:
    """Rename any journal still carrying its legacy English name/description
    to the French SYSCOHADA-appropriate text. Matches by code, idempotent."""
    defaults_by_code = {code: (name, description) for code, name, description in DEFAULT_JOURNALS}
    for journal in Journal.query.all():
        defaults = defaults_by_code.get(journal.code)
        if not defaults:
            continue
        french_name, french_description = defaults
        if journal.name != french_name:
            journal.name = french_name
        if journal.description != french_description:
            journal.description = french_description
    db.session.commit()


def _is_numeric_series(series):
    if series.empty:
        return False
    try:
        numeric = pd.to_numeric(series, errors="coerce")
        non_null = numeric.dropna()
        return non_null.shape[0] > 0 and non_null.shape[0] >= max(1, min(3, len(series) // 5))
    except Exception:
        return False


def _normalize_name(value):
    return str(value).strip().lower().replace(" ", "_")


def _safe_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _detect_data_profile(df):
    columns = []
    issues = []
    for col in list(df.columns):
        s = df[col]
        dtype = str(s.dtype)
        missing = int(s.isna().sum())
        missing_pct = round((missing / len(df)) * 100, 2) if len(df) else 0.0
        unique = int(s.nunique(dropna=True))
        sample = s.dropna().head(5).tolist()
        col_info = {
            "name": str(col),
            "dtype": dtype,
            "missing": missing,
            "missing_pct": missing_pct,
            "unique": unique,
            "sample_values": sample,
            "numeric": bool(_is_numeric_series(s)),
            "date_like": False,
        }
        try:
            parsed = pd.to_datetime(s, errors="coerce", format="mixed")
            if parsed.notna().sum() / max(1, len(s)) > 0.5:
                col_info["date_like"] = True
        except Exception:
            pass
        columns.append(col_info)

    if df.duplicated().sum() > 0:
        issues.append(f"{int(df.duplicated().sum())} lignes en double détectées.")
    for col in columns:
        if col["missing_pct"] > 20:
            issues.append(f"La colonne '{col['name']}' a {col['missing_pct']}% de valeurs manquantes.")

    score = max(0, 100 - (len(issues) * 10) - (sum(c["missing_pct"] for c in columns if c["missing_pct"] > 10) / max(1, len(columns))))
    return {
        "row_count": int(len(df)),
        "column_count": int(len(df.columns)),
        "columns": columns,
        "quality_issues": issues,
        "quality_score": round(score, 2),
        "duplicate_rows": int(df.duplicated().sum()),
    }


def _extract_numeric_targets(df):
    numeric_cols = []
    for col in df.columns:
        s = df[col]
        if _is_numeric_series(s):
            numeric_cols.append(str(col))
    score_keywords = ["revenue", "sales", "turnover", "amount", "income", "profit", "margin", "expense", "cost", "cash", "value", "total"]
    candidates = []
    for col in numeric_cols:
        name = _normalize_name(col)
        if any(keyword in name for keyword in score_keywords):
            candidates.append(col)
    if not candidates:
        candidates = numeric_cols[:5]
    return candidates


def _generate_charts(df, profile):
    numeric_cols = _extract_numeric_targets(df)
    charts = []
    if numeric_cols:
        first_numeric = numeric_cols[0]
        values = df[first_numeric].dropna().head(10).tolist()
        labels = [str(index + 1) for index in range(len(values))]
        charts.append({"type": "bar", "title": f"Top valeurs de {first_numeric}", "labels": labels, "series": [{"name": first_numeric, "data": [float(v) for v in values]}]})

    for col in df.columns:
        col_norm = _normalize_name(col)
        if col_norm.endswith("_date") or col_norm.endswith("date") or col_norm in {"date", "month", "period", "jour", "journee"}:
            date_values = pd.to_datetime(df[col], errors="coerce").dropna()
            if len(date_values) > 0:
                month_labels = []
                month_totals = []
                by_month = pd.Series(date_values).dt.to_period("M").value_counts().sort_index()
                month_labels = [str(v) for v in by_month.index.astype(str)]
                month_totals = [int(v) for v in by_month.values]
                charts.append({"type": "line", "title": "Volume par période", "labels": month_labels, "series": [{"name": "Transactions", "data": month_totals}]})
                break
    if not charts:
        charts.append({"type": "doughnut", "title": "Distribution", "labels": ["Données", "Qualité"], "series": [{"name": "Aperçu", "data": [1, 0]}]})
    return charts


def _build_forecast(df):
    if df.empty or len(df) < 3:
        return {"status": "insufficient_data", "message": "Pas assez de données historiques pour générer une prévision fiable.", "forecast": []}

    numeric_cols = _extract_numeric_targets(df)
    if not numeric_cols:
        return {"status": "insufficient_data", "message": "Aucune colonne quantitative exploitable n’a été détectée.", "forecast": []}

    target_col = numeric_cols[0]
    date_candidates = [col for col in df.columns if "date" in _normalize_name(col) or "period" in _normalize_name(col) or "month" in _normalize_name(col)]
    if not date_candidates:
        return {"status": "insufficient_data", "message": "Aucune colonne de date n’a été détectée pour établir une tendance par période.", "forecast": []}

    date_col = date_candidates[0]
    try:
        series = df[[date_col, target_col]].dropna().copy()
        series[date_col] = pd.to_datetime(series[date_col], errors="coerce")
        series = series.dropna(subset=[date_col])
        series = series.sort_values(date_col)
        if len(series) < 3:
            raise ValueError
        series["month_index"] = range(len(series))
        values = pd.to_numeric(series[target_col], errors="coerce").fillna(0)
        slope = float((values.iloc[-1] - values.iloc[0]) / max(1, len(values) - 1))
        forecast = []
        for offset in range(1, 7):
            forecast_value = values.iloc[-1] + (slope * offset)
            forecast.append({"label": f"M+{offset}", "value": round(float(forecast_value), 2)})
        return {
            "status": "ok",
            "target": target_col,
            "date_column": date_col,
            "method": "Tendance linéaire par période",
            "confidence": "Faible à moyenne — basé sur l’historique disponible",
            "forecast": forecast,
        }
    except Exception:
        return {"status": "insufficient_data", "message": "Le modèle de prévision n’a pas pu être calculé sur ce jeu de données.", "forecast": []}


def _generate_insights(df):
    profile = _detect_data_profile(df)
    insights = []
    numeric_cols = _extract_numeric_targets(df)
    if not numeric_cols:
        insights.append("Aucune colonne quantitative exploitable n’a été trouvée. Le jeu de données semble surtout qualitatif ou incomplet.")
    else:
        target_col = numeric_cols[0]
        total = pd.to_numeric(df[target_col], errors="coerce").sum()
        avg = pd.to_numeric(df[target_col], errors="coerce").mean()
        insights.append(f"La colonne '{target_col}' représente un total estimé de {round(float(total), 2)} avec une moyenne de {round(float(avg), 2)}.")

    if profile["quality_issues"]:
        insights.append("Le profil de données a détecté des problèmes de qualité. Ils doivent être contrôlés avant de prendre des décisions stratégiques.")
    else:
        insights.append("Le jeu de données est globalement propre et exploitable pour des analyses de gestion.")

    for col in df.columns:
        if "customer" in _normalize_name(col) or "client" in _normalize_name(col):
            counts = df[col].value_counts(dropna=True)
            if not counts.empty:
                top_value = counts.idxmax()
                insights.append(f"Le client ou segment le plus fréquent est '{top_value}'.")
                break
    return insights


def _generate_analysis(df):
    profile = _detect_data_profile(df)
    numeric_cols = _extract_numeric_targets(df)
    total_metrics = []
    if numeric_cols:
        for col in numeric_cols[:4]:
            values = pd.to_numeric(df[col], errors="coerce").dropna()
            if not values.empty:
                total_metrics.append({
                    "label": col,
                    "value": round(float(values.sum()), 2),
                    "delta": round(float(values.pct_change().mean() * 100), 2) if len(values) > 1 else 0.0,
                })
    charts = _generate_charts(df, profile)
    insights = _generate_insights(df)
    forecast = _build_forecast(df)
    return {
        "profile": profile,
        "kpis": total_metrics,
        "insights": insights,
        "charts": charts,
        "forecast": forecast,
        "generated_at": datetime.utcnow().isoformat(),
    }


def _call_openai_chat(api_key: str, model: str, system_prompt: str, user_prompt: str) -> str:
    """Raw call to the OpenAI Chat Completions API. Raises on any failure
    (network error, timeout, bad key, non-2xx) so the caller can fall back."""
    if requests is None:
        raise RuntimeError("Le module 'requests' n'est pas disponible dans cet environnement.")
    response = requests.post(
        "https://api.openai.com/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={
            "model": model or "gpt-4o-mini",
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.2,
            "max_tokens": 500,
        },
        timeout=20,
    )
    response.raise_for_status()
    data = response.json()
    return data["choices"][0]["message"]["content"].strip()


def _build_dataset_context(analysis, df, max_rows: int = 20, max_chars: int = 4000) -> str:
    """Compact textual summary of the uploaded dataset (profile, insights,
    KPIs, and a row sample) used to ground the LLM's answer in the actual
    uploaded data instead of letting it hallucinate."""
    profile = analysis.get("profile", {}) or {}
    parts = [
        f"Colonnes ({profile.get('column_count', len(df.columns))}): {', '.join(str(c) for c in df.columns)}",
        f"Nombre de lignes: {profile.get('row_count', len(df))}",
    ]
    if analysis.get("kpis"):
        kpi_lines = "; ".join(f"{k['label']}={k['value']}" for k in analysis["kpis"])
        parts.append(f"Indicateurs calculés: {kpi_lines}")
    if analysis.get("insights"):
        parts.append("Observations déjà générées: " + " | ".join(analysis["insights"]))
    try:
        sample_csv = df.head(max_rows).to_csv(index=False)
    except Exception:
        sample_csv = ""
    parts.append("Échantillon de données (CSV):\n" + sample_csv)
    context = "\n".join(parts)
    return context[:max_chars]


def _answer_question_llm(question, analysis, df, api_key, model):
    context = _build_dataset_context(analysis, df)
    system_prompt = (
        "Tu es un analyste financier et data analyst pour une PME utilisant un logiciel de comptabilité "
        "OHADA/SYSCOHADA. Réponds en français, de façon concise (5 phrases maximum), en te basant "
        "STRICTEMENT sur les données fournies ci-dessous. Si les données ne permettent pas de répondre "
        "avec certitude, dis-le clairement plutôt que d'inventer un chiffre."
    )
    user_prompt = f"Données disponibles:\n{context}\n\nQuestion de l'utilisateur: {question}"
    answer_text = _call_openai_chat(api_key, model, system_prompt, user_prompt)
    return {"answer": answer_text, "supporting_chart": None, "source": "ia"}


def _answer_question(question, analysis, df, api_key: str = "", model: str = ""):
    """Answer a natural-language question about an uploaded dataset. Uses a
    real LLM call when an OpenAI API key is configured in Admin Settings;
    otherwise (or if the call fails for any reason — no network, bad key,
    rate limit) falls back to the deterministic keyword heuristic below so
    the feature never breaks, it just gets less capable."""
    if api_key:
        try:
            return _answer_question_llm(question, analysis, df, api_key, model)
        except Exception:
            pass
    result = _answer_question_heuristic(question, analysis, df)
    result["source"] = "heuristique"
    return result


def _answer_question_heuristic(question, analysis, df):
    question_lower = question.lower()
    numeric_cols = _extract_numeric_targets(df)
    result = {
        "answer": "Je peux répondre à cette question à partir des données chargées, mais le niveau de fiabilité dépend de la structure du jeu de données.",
        "supporting_chart": None,
    }

    if "forecast" in question_lower or "prévision" in question_lower:
        result["answer"] = analysis["forecast"].get("message") or "La prévision est calculée à partir de la tendance historique observée sur la série la plus significative."
        if analysis["forecast"].get("forecast"):
            result["answer"] += " Valeurs estimées: " + "; ".join(f"{item['label']}={item['value']}" for item in analysis["forecast"]["forecast"])
        return result

    if "profit" in question_lower or "marge" in question_lower:
        if "profit" in df.columns or "margin" in df.columns:
            profit_series = pd.to_numeric(df["profit" if "profit" in df.columns else "margin"], errors="coerce")
            result["answer"] = f"Marge totale estimée: {round(float(profit_series.sum()), 2)}."
        elif len(numeric_cols) >= 2:
            target = numeric_cols[0]
            total = float(pd.to_numeric(df[target], errors="coerce").sum())
            result["answer"] = f"Le total de '{target}' est de {round(total, 2)}."
        return result

    if "customer" in question_lower or "client" in question_lower:
        for col in df.columns:
            if "customer" in _normalize_name(col) or "client" in _normalize_name(col):
                if numeric_cols:
                    total_by_customer = pd.to_numeric(df[numeric_cols[0]], errors="coerce").groupby(df[col]).sum()
                    top_customer = total_by_customer.idxmax()
                    result["answer"] = f"Le client le plus important est '{top_customer}' avec un total de {round(float(total_by_customer.max()), 2)}."
                    return result

    if "revenue" in question_lower or "vent" in question_lower or "chiffre" in question_lower:
        for col in df.columns:
            if any(key in _normalize_name(col) for key in ["revenue", "sales", "turnover", "amount", "income"]):
                total = float(pd.to_numeric(df[col], errors="coerce").sum())
                result["answer"] = f"Le revenu total observé pour '{col}' est estimé à {round(total, 2)}."
                return result

    if "anomaly" in question_lower or "risque" in question_lower or "ecart" in question_lower:
        issues = analysis["profile"]["quality_issues"]
        if issues:
            result["answer"] = "Les principaux risques sont: " + "; ".join(issues[:3])
        else:
            result["answer"] = "Aucun risque majeur n’a été détecté sur la base de la structure actuelle des données."
        return result

    if any(word in question_lower for word in ["top", "most", "meilleur"]):
        if numeric_cols:
            target = numeric_cols[0]
            result["answer"] = f"La mesure la plus significative est '{target}', avec une somme totale de {round(float(pd.to_numeric(df[target], errors='coerce').sum()), 2)}."
            return result

    if analysis["insights"]:
        result["answer"] = analysis["insights"][0]
    return result


def _dataframe_from_bytes(file_bytes: bytes, file_type: str):
    """Parse uploaded-dataset bytes into a DataFrame. Shared by the initial
    upload (which also persists the bytes) and by the Q&A route (which
    re-reads them from the DB — there is no local disk involved anywhere in
    this flow, which matters on serverless hosts with an ephemeral
    filesystem)."""
    if pd is None:
        raise RuntimeError("Pandas n’est pas disponible dans l’environnement actuel.")

    if file_type == "csv":
        return pd.read_csv(BytesIO(file_bytes))
    if file_type == "excel":
        return pd.read_excel(BytesIO(file_bytes), engine="openpyxl")
    if file_type == "json":
        text = file_bytes.decode("utf-8", errors="ignore")
        return pd.read_json(StringIO(text))
    if file_type == "pdf":
        if PdfReader is None:
            return pd.DataFrame({"source": ["pdf_text"], "value": ["PDF parsing unavailable"]})
        reader = PdfReader(BytesIO(file_bytes))
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
        rows = [line.strip() for line in text.splitlines() if line.strip()]
        return pd.DataFrame({"text": rows[:200]})
    raise ValueError(f"The file type '{file_type}' is not supported.")


def _create_upload_record(company_id, uploaded_file, file_type):
    file_bytes = uploaded_file.read()
    df = _dataframe_from_bytes(file_bytes, file_type)

    if df is None or df.empty:
        raise ValueError("Le fichier téléchargé ne contient pas de données exploitables.")

    analysis = _generate_analysis(df)
    upload = DataUpload(
        company_id=company_id,
        original_name=uploaded_file.filename,
        saved_name=uploaded_file.filename,
        file_type=file_type,
        file_size=len(file_bytes),
        file_data=file_bytes,
        status="processed",
        row_count=len(df),
        column_count=len(df.columns),
        profile_json=json.dumps(analysis["profile"]),
        insights_json=json.dumps(analysis["insights"]),
        dashboard_json=json.dumps({"charts": analysis["charts"], "kpis": analysis["kpis"]}),
        forecast_json=json.dumps(analysis["forecast"]),
        summary_json=json.dumps({"title": uploaded_file.filename, "analysis": analysis}),
    )
    db.session.add(upload)
    db.session.commit()
    return upload, analysis


def _seed_password(default: str) -> str:
    """Mot de passe connu en local (SQLite) seulement. Sur un vrai serveur, les comptes de départ reçoivent un mot de passe aléatoire."""
    return default if db.engine.dialect.name == "sqlite" else secrets.token_urlsafe(32)


def seed_data(app: Flask) -> None:
    default_plans = [
        {
            "name": "Free",
            "display_name": "Free",
            "price_monthly": 0.0,
            "price_yearly": 0.0,
            "max_companies": 1,
            "modules": ["accounting", "dashboard", "reports"],
            "is_default": True,
        },
        {
            "name": "Standard",
            "display_name": "Standard",
            "price_monthly": 5000.0,
            "price_yearly": 39000.0,
            "max_companies": 5,
            "modules": ["accounting", "dashboard", "reports", "banking", "invoices", "customers", "suppliers", "analytics"],
            "is_default": False,
        },
        {
            "name": "Premium",
            "display_name": "Premium",
            "price_monthly": 15000.0,
            "price_yearly": 120000.0,
            "max_companies": 20,
            "modules": ["accounting", "dashboard", "reports", "banking", "invoices", "customers", "suppliers", "analytics", "ai", "multi_company", "api"],
            "is_default": False,
        },
    ]

    for plan_data in default_plans:
        plan = MembershipPlan.query.filter_by(name=plan_data["name"]).first()
        if plan is None:
            plan = MembershipPlan(
                name=plan_data["name"],
                display_name=plan_data["display_name"],
                price_monthly=plan_data["price_monthly"],
                price_yearly=plan_data["price_yearly"],
                max_companies=plan_data["max_companies"],
                modules_json=json.dumps(plan_data["modules"]),
                is_default=plan_data["is_default"],
            )
            db.session.add(plan)
        # Une formule existante garde les prix et modules réglés dans l'administration.

    default_plan = MembershipPlan.query.filter_by(is_default=True).first() or MembershipPlan.query.filter_by(name="Free").first()
    if default_plan:
        for other in MembershipPlan.query.filter(MembershipPlan.id != default_plan.id).all():
            other.is_default = False

    if not AppSetting.query.filter_by(key="smtp_host").first():
        set_setting("smtp_host", "smtp.gmail.com")
    if not AppSetting.query.filter_by(key="smtp_port").first():
        set_setting("smtp_port", "587")
    if not AppSetting.query.filter_by(key="smtp_username").first():
        set_setting("smtp_username", "")
    if not AppSetting.query.filter_by(key="smtp_password").first():
        set_setting("smtp_password", "")
    if not AppSetting.query.filter_by(key="smtp_from_email").first():
        set_setting("smtp_from_email", "noreply@ohada.local")
    if not AppSetting.query.filter_by(key="openai_api_key").first():
        set_setting("openai_api_key", "")
    if not AppSetting.query.filter_by(key="openai_model").first():
        set_setting("openai_model", "gpt-4o-mini")
    if not AppSetting.query.filter_by(key="whatsapp_number").first():
        set_setting("whatsapp_number", "+447846894377")
    if not AppSetting.query.filter_by(key="contact_notify_email").first():
        set_setting("contact_notify_email", "")

    company = Company.query.first()
    if company is None:
        company = Company(
            name="OHADA Demo SAS",
            tax_id="CI-00123456",
            address="Abidjan, Côte d'Ivoire",
            currency="XOF",
            country="CI",
            ohada_version="SYSCOHADA",
        )
        db.session.add(company)
        db.session.flush()

    # ADMIN_EMAIL (fichier .env) : adresse réelle du propriétaire, pour recevoir le lien « mot de passe oublié ».
    admin_email = os.getenv("ADMIN_EMAIL") or "admin@ohada.local"
    admin = User.query.filter_by(email=admin_email).first()
    if admin is None:
        admin = User(
            name="System Admin",
            email=admin_email,
            role="admin",
            country="CI",
            company_id=company.id,
            membership_plan_id=default_plan.id if default_plan else None,
            is_platform_admin=True,
        )
        admin.set_password(_seed_password("admin123"))
        db.session.add(admin)
    else:
        if default_plan and admin.membership_plan_id is None:
            admin.membership_plan_id = default_plan.id
        if not admin.is_platform_admin:
            admin.is_platform_admin = True
    ensure_user_company_membership(admin, company, role='admin')

    demo_user = User.query.filter_by(email="demo@ohada.local").first()
    if demo_user is None:
        demo_user = User(
            name="Demo User",
            email="demo@ohada.local",
            role="user",
            country="CI",
            company_id=company.id,
            membership_plan_id=default_plan.id if default_plan else None,
        )
        demo_user.set_password(_seed_password("demo123"))
        db.session.add(demo_user)
    ensure_user_company_membership(demo_user, company, role='member')
    
    readonly_user = User.query.filter_by(email="demo.readonly@ohada.local").first()
    if readonly_user is None:
        readonly_user = User(
            name="Demo Read Only",
            email="demo.readonly@ohada.local",
            role="readonly",
            country="CI",
            company_id=company.id,
            membership_plan_id=default_plan.id if default_plan else None,
        )
        readonly_user.set_password(_seed_password("readonly123"))
        db.session.add(readonly_user)
    ensure_user_company_membership(readonly_user, company, role='readonly')

    if not Journal.query.filter_by(company_id=company.id).first():
        for code, name, description in DEFAULT_JOURNALS:
            db.session.add(Journal(company_id=company.id, code=code, name=name, description=description, is_system=True))

    if not Customer.query.filter_by(company_id=company.id).first():
        demo_customer = Customer(company_id=company.id, name="African Retail Group", email="billing@africanretail.com", phone="+225 07000000", address="Abidjan")
        demo_supplier = Supplier(company_id=company.id, name="Office Supplies Africa", contact_person="A. Koffi", email="contact@officesupplies.af", phone="+225 06000000", address="Yamoussoukro")
        db.session.add_all([demo_customer, demo_supplier])

    db.session.commit()
    add_default_accounts(company)

    if not JournalEntry.query.filter_by(company_id=company.id, reference="CAP-001").first():
        general_journal = Journal.query.filter_by(company_id=company.id, code="GEN").first()
        cash_account = Account.query.filter_by(company_id=company.id, account_code="571").first()
        bank_account = Account.query.filter_by(company_id=company.id, account_code="521").first()
        capital_account = Account.query.filter_by(company_id=company.id, account_code="101").first()
        if general_journal and cash_account and bank_account and capital_account:
            capital_entry = JournalEntry(
                company_id=company.id,
                journal_id=general_journal.id,
                entry_date=datetime.utcnow().date(),
                reference="CAP-001",
                description="Capital social initial et trésorerie de départ.",
                document_type="opening_balance",
                status="posted",
                created_by="admin",
                posted_at=datetime.utcnow(),
            )
            db.session.add(capital_entry)
            db.session.flush()
            db.session.add_all([
                JournalEntryLine(entry_id=capital_entry.id, account_id=bank_account.id, debit=2300000.0, credit=0.0, narration="Ouverture de compte bancaire"),
                JournalEntryLine(entry_id=capital_entry.id, account_id=cash_account.id, debit=150000.0, credit=0.0, narration="Fonds de caisse initial"),
                JournalEntryLine(entry_id=capital_entry.id, account_id=capital_account.id, debit=0.0, credit=2450000.0, narration="Apport en capital"),
            ])
            db.session.commit()

    if not JournalEntry.query.filter_by(company_id=company.id, reference="INV-001").first():
        sales_journal = Journal.query.filter_by(company_id=company.id, code="SALES").first()
        cash_account = Account.query.filter_by(company_id=company.id, account_code="571").first()
        sales_account = Account.query.filter_by(company_id=company.id, account_code="701").first()
        receivables_account = Account.query.filter_by(company_id=company.id, account_code="411").first()
        if sales_journal and cash_account and sales_account and receivables_account:
            invoice_entry = JournalEntry(
                company_id=company.id,
                journal_id=sales_journal.id,
                entry_date=datetime.utcnow().date(),
                reference="INV-001",
                description="Facture client de démonstration.",
                document_type="invoice",
                status="posted",
                created_by="admin",
                posted_at=datetime.utcnow(),
            )
            db.session.add(invoice_entry)
            db.session.flush()
            db.session.add_all([
                JournalEntryLine(entry_id=invoice_entry.id, account_id=receivables_account.id, debit=150000.0, credit=0.0, narration="Créance client sur facture INV-001"),
                JournalEntryLine(entry_id=invoice_entry.id, account_id=sales_account.id, debit=0.0, credit=150000.0, narration="Vente de démonstration"),
            ])

            payment_entry = JournalEntry(
                company_id=company.id,
                journal_id=sales_journal.id,
                entry_date=datetime.utcnow().date(),
                reference="INV-001-PAY",
                description="Règlement de facture client.",
                document_type="payment",
                status="posted",
                created_by="admin",
                posted_at=datetime.utcnow(),
            )
            db.session.add(payment_entry)
            db.session.flush()
            db.session.add_all([
                JournalEntryLine(entry_id=payment_entry.id, account_id=cash_account.id, debit=150000.0, credit=0.0, narration="Encaissement de la facture"),
                JournalEntryLine(entry_id=payment_entry.id, account_id=receivables_account.id, debit=0.0, credit=150000.0, narration="Règlement client"),
            ])
            db.session.commit()

    if not Invoice.query.filter_by(company_id=company.id).first():
        customer = Customer.query.filter_by(company_id=company.id).first()
        if customer:
            invoice = Invoice(
                company_id=company.id,
                customer_id=customer.id,
                invoice_number="INV-001",
                issue_date=datetime.utcnow().date(),
                due_date=datetime.utcnow().date(),
                total_amount=150000.0,
                status="paid",
                invoice_type="invoice",
            )
            db.session.add(invoice)
            db.session.commit()

    if not BankAccount.query.filter_by(company_id=company.id).first():
        bank_account = BankAccount(
            company_id=company.id,
            name="Compte bancaire principal",
            bank_name="Bank of Africa",
            account_number="CI-001-23456",
            account_type="bank",
            currency="XOF",
            opening_balance=2300000.0,
            current_balance=2300000.0,
            is_active=True,
        )
        db.session.add(bank_account)
        db.session.flush()
        db.session.add_all([
            BankTransaction(
                company_id=company.id,
                bank_account_id=bank_account.id,
                transaction_date=datetime.utcnow().date(),
                reference="BTR-001",
                description="Apport initial du capital",
                amount=2300000.0,
                transaction_type="credit",
                counterparty="Capital social",
                is_reconciled=True,
                reconciled_at=datetime.utcnow(),
            ),
            BankTransaction(
                company_id=company.id,
                bank_account_id=bank_account.id,
                transaction_date=datetime.utcnow().date(),
                reference="BTR-002",
                description="Frais de fonctionnement",
                amount=45000.0,
                transaction_type="debit",
                counterparty="Office Supplies Africa",
                is_reconciled=False,
            ),
        ])
        db.session.commit()


app = create_app()


@app.route("/")
def index():
    return render_template("home.html")


@app.route("/pricing")
def pricing():
    plans_by_name = {plan.name: plan for plan in MembershipPlan.query.all()}
    return render_template("pricing.html", plans_by_name=plans_by_name)


@app.route("/ohada")
def ohada():
    return render_template("ohada.html", countries=OHADA_COUNTRIES)


@app.route("/enterprise")
def enterprise():
    return render_template("enterprise.html")


@app.route("/demo")
def demo():
    return render_template("demo.html")


@app.route("/compare")
def compare():
    return render_template("compare.html")


@app.route("/legal")
def legal():
    return render_template("legal.html")


@app.route("/terms")
def terms():
    return render_template("terms.html")


@app.route("/privacy")
def privacy():
    return render_template("privacy.html")


@app.route("/features")
def features():
    return render_template("features.html")


@app.route("/contact", methods=["GET", "POST"])
def contact():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip()
        company_name = request.form.get("company", "").strip()
        message = request.form.get("message", "").strip()

        if not name or not email or not message or "@" not in email:
            flash("Merci de renseigner votre nom, un e-mail valide et votre message.", "error")
            return render_template("contact.html", form_data=request.form)

        contact_message = ContactMessage(name=name, email=email, company_name=company_name, message=message)
        db.session.add(contact_message)
        db.session.commit()

        notify_email = get_setting("contact_notify_email", "")
        sent = send_email(
            notify_email,
            f"Nouveau message de contact — {name}",
            f"Nom: {name}\nE-mail: {email}\nSociété: {company_name or '—'}\n\nMessage:\n{message}",
        ) if notify_email else False
        contact_message.emailed = sent
        db.session.commit()

        flash("Merci, votre message a bien été reçu. Notre équipe vous répondra sous peu.", "success")
        return redirect(url_for("contact"))

    return render_template("contact.html", form_data=None)


@app.route("/newsletter/subscribe", methods=["POST"])
def newsletter_subscribe():
    email = request.form.get("email", "").strip()
    redirect_target = request.form.get("next") or url_for("index")

    if not email or not EMAIL_RE.match(email):
        flash("Merci de renseigner une adresse e-mail valide.", "error")
        return redirect(f"{redirect_target}#newsletter")

    subscriber, created, reactivated = subscribe_or_reactivate(email, source="homepage")
    if created or reactivated:
        flash("Merci ! Votre inscription à la newsletter est confirmée.", "success")
    else:
        flash("Cette adresse est déjà abonnée à la newsletter.", "success")
    return redirect(f"{redirect_target}#newsletter")


@app.route("/newsletter/unsubscribe/<string:token>")
def newsletter_unsubscribe(token):
    subscriber = NewsletterSubscriber.query.filter_by(unsubscribe_token=token).first()
    if not subscriber:
        return render_template("newsletter_unsubscribe.html", valid=False), 404

    if subscriber.status != "unsubscribed":
        subscriber.status = "unsubscribed"
        subscriber.unsubscribed_at = datetime.utcnow()
        db.session.commit()

    return render_template("newsletter_unsubscribe.html", valid=True, email=subscriber.email)


@app.route("/register", methods=["GET", "POST"])
def register():
    plans = MembershipPlan.query.order_by(MembershipPlan.price_monthly.asc()).all()
    selected_plan_name = "Free"
    invite_token = request.args.get("invite_token") or request.form.get("invite_token")

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip()
        company_name = request.form.get("company_name", "").strip()
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")
        selected_plan_name = request.form.get("plan", "Free").strip() or "Free"

        if not name or not email or not password:
            flash("Tous les champs sont requis.", "error")
            return render_template("register.html", plans=plans, selected_plan_name=selected_plan_name, invite_token=invite_token)

        if password != confirm:
            flash("Les mots de passe ne correspondent pas.", "error")
            return render_template("register.html", plans=plans, selected_plan_name=selected_plan_name, invite_token=invite_token)

        if User.query.filter_by(email=email).first():
            flash("Un utilisateur avec cet e-mail existe déjà.", "error")
            return render_template("register.html", plans=plans, selected_plan_name=selected_plan_name, invite_token=invite_token)

        selected_plan = MembershipPlan.query.filter_by(name=selected_plan_name).first() or MembershipPlan.query.filter_by(name="Free").first() or MembershipPlan.query.first()

        # Only trust the invite if its token is valid, still pending, and was
        # actually issued to this email address.
        invite = None
        if invite_token:
            candidate = CompanyInvitation.query.filter_by(token=invite_token, status="pending").first()
            if candidate and candidate.email.lower() == email.lower():
                invite = candidate

        if invite:
            company = invite.company
        else:
            # Self-service signup: this is a multi-tenant SaaS, so every new
            # account gets its own isolated company and SYSCOHADA chart of
            # accounts — never the shared/first company in the database.
            company = Company(name=company_name or f"Société de {name}", currency="XOF", country="CI", ohada_version="SYSCOHADA")
            db.session.add(company)
            db.session.flush()
            add_default_accounts(company)

        user = User(
            name=name,
            email=email,
            company_id=company.id,
            role="admin",
            membership_plan_id=(selected_plan.id if selected_plan else None),
        )
        user.set_password(password)
        db.session.add(user)
        db.session.flush()

        if invite:
            # Attach the user to the invited company but keep membership
            # pending for admin approval.
            ensure_user_company_membership(user, invite.company, role=invite.role or "member")
            m = UserCompany.query.filter_by(user_id=user.id, company_id=invite.company.id).first()
            if m:
                m.is_active = False
                db.session.add(m)
            invite.status = "requested"
            invite.accepted_at = datetime.utcnow()
            db.session.add(invite)
        else:
            ensure_user_company_membership(user, company, role="admin")

        db.session.commit()
        ensure_newsletter_subscription(email, user_id=user.id, source="registration")
        login_user(user)
        if invite:
            flash("Inscription terminée. Votre demande d'accès à la société est en attente de validation par un administrateur.", "success")
        else:
            flash("Inscription terminée. Bienvenue sur OHADA360 !", "success")
        return redirect(url_for("dashboard"))

    return render_template("register.html", plans=plans, selected_plan_name=selected_plan_name, invite_token=invite_token)


@app.route("/dev-login/<string:role>")
def dev_login(role):
    if app.config.get("DEBUG") is not True:
        flash("Developer shortcuts are available only in development mode.", "error")
        return redirect(url_for("login"))

    email_map = {
        "admin": "admin@ohada.local",
        "demo": "demo@ohada.local",
        "readonly": "demo.readonly@ohada.local",
    }
    email = email_map.get(role)
    if not email:
        flash("Unknown demo account.", "error")
        return redirect(url_for("login"))

    user = User.query.filter_by(email=email).first()
    if not user:
        flash("The requested demo account does not exist.", "error")
        return redirect(url_for("login"))

    login_user(user)
    return redirect(url_for("dashboard"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip()
        password = request.form.get("password", "")
        if not rate_ok("login", 12, 600):
            flash("Trop d'essais. Réessayez dans dix minutes.", "error")
            return render_template("login.html"), 429

        user = User.query.filter(func.lower(User.email) == email.lower()).first()
        if user and user.check_password(password):
            login_user(user)
            next_url = request.args.get("next") or ""
            if not next_url.startswith("/") or next_url[1:2] in ("/", "\\"):
                next_url = url_for("dashboard")
            return redirect(next_url)

        flash("E-mail ou mot de passe incorrect.", "error")

    return render_template("login.html")


_attempts: dict = {}


def rate_ok(name: str, limit: int, seconds: int) -> bool:
    import time
    if app.config.get("TESTING"):
        return True
    key, now = (name, request.remote_addr), time.time()
    _attempts[key] = [t for t in _attempts.get(key, []) if now - t < seconds] + [now]
    return len(_attempts[key]) <= limit


def _reset_serializer():
    from itsdangerous import URLSafeTimedSerializer
    return URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="reset-password")


def reset_link(user) -> str:
    """Lien valable une heure. Il contient la fin de l'empreinte du mot de passe : il ne sert donc qu'une fois."""
    token = _reset_serializer().dumps([user.id, user.password_hash[-12:]])
    return os.getenv("SITE_URL", request.url_root if request else "").rstrip("/") + "/reset/" + token


def send_reset(user) -> bool:
    return send_email(user.email, "Choisissez votre mot de passe OHADA360",
                      f"Bonjour {user.name},\n\nOuvrez ce lien pour choisir votre mot de passe. Il est valable une heure :\n\n{reset_link(user)}\n\n"
                      "Si vous n'avez rien demandé, ignorez ce message.\n\nOHADA360")


@app.route("/forgot", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        user = User.query.filter(func.lower(User.email) == request.form.get("email", "").strip().lower()).first()
        if user and rate_ok("forgot", 5, 3600):
            send_reset(user)
        flash("Si un compte existe avec cette adresse, un lien vient d'être envoyé.", "success")
        return redirect(url_for("login"))
    return render_template("password.html", token=None)


@app.route("/reset/<string:token>", methods=["GET", "POST"])
def reset_password(token):
    user = None
    try:
        uid, tail = _reset_serializer().loads(token, max_age=3600)
        user = db.session.get(User, uid)
        if user and user.password_hash[-12:] != tail:
            user = None
    except Exception:
        pass
    if not user:
        flash("Ce lien n'est plus valable. Demandez-en un nouveau.", "error")
        return redirect(url_for("forgot_password"))
    if request.method == "POST":
        password = request.form.get("password", "")
        if len(password) < 8 or password != request.form.get("confirm", ""):
            flash("Il faut au moins 8 caractères, identiques dans les deux champs.", "error")
        else:
            user.set_password(password)
            db.session.commit()
            login_user(user)
            flash("Votre mot de passe est enregistré.", "success")
            return redirect(url_for("dashboard"))
    return render_template("password.html", token=token)


@app.route("/logout", methods=["GET", "POST"])
@login_required
def logout():
    logout_user()
    flash("Vous avez été déconnecté avec succès.", "success")
    return redirect(url_for("login"))


@app.route("/dashboard")
@login_required
def dashboard():
    company = current_user.company or Company.query.first()
    if not company:
        flash("Create a company before using the dashboard.", "warning")
        return redirect(url_for("companies"))

    total_revenue = (
        db.session.query(func.coalesce(func.sum(JournalEntryLine.credit), 0))
        .select_from(JournalEntryLine)
        .join(JournalEntry, JournalEntryLine.entry_id == JournalEntry.id)
        .join(Account, JournalEntryLine.account_id == Account.id)
        .filter(
            JournalEntry.company_id == company.id,
            JournalEntry.status == "posted",
            Account.account_class == "income",
        )
        .scalar()
        or 0
    )

    total_expenses = (
        db.session.query(func.coalesce(func.sum(JournalEntryLine.debit), 0))
        .select_from(JournalEntryLine)
        .join(JournalEntry, JournalEntryLine.entry_id == JournalEntry.id)
        .join(Account, JournalEntryLine.account_id == Account.id)
        .filter(
            JournalEntry.company_id == company.id,
            JournalEntry.status == "posted",
            Account.account_class == "expense",
        )
        .scalar()
        or 0
    )

    bank_accounts = BankAccount.query.filter_by(company_id=company.id).all()
    total_bank_balance = sum((account.current_balance or 0.0) for account in bank_accounts)
    recent_entries = JournalEntry.query.filter_by(company_id=company.id).order_by(JournalEntry.created_at.desc()).limit(5).all()
    invoice_count = Invoice.query.filter_by(company_id=company.id).count()
    paid_invoices = Invoice.query.filter_by(company_id=company.id, status="paid").count()
    draft_invoices = Invoice.query.filter_by(company_id=company.id, status="draft").count()
    net_margin = float(total_revenue) - float(total_expenses)

    metrics = {
        "companies": Company.query.count(),
        "accounts": Account.query.filter_by(company_id=company.id).count(),
        "customers": Customer.query.filter_by(company_id=company.id).count(),
        "suppliers": Supplier.query.filter_by(company_id=company.id).count(),
        "invoices": invoice_count,
        "paid_invoices": paid_invoices,
        "draft_invoices": draft_invoices,
        "total_revenue": float(total_revenue),
        "total_expenses": float(total_expenses),
        "net_margin": net_margin,
        "bank_balance": total_bank_balance,
    }

    current_plan = current_user.membership_plan if current_user and current_user.membership_plan else get_default_membership_plan()
    company_count = len(get_user_companies(current_user))
    plan_limit = get_user_company_limit(current_user)
    membership = {
        "plan_name": (current_plan.display_name or current_plan.name) if current_plan else "Free",
        "monthly_price": float(current_plan.price_monthly) if current_plan and current_plan.price_monthly is not None else 0.0,
        "company_count": company_count,
        "company_limit": plan_limit,
        "remaining_companies": max(plan_limit - company_count, 0),
        "modules": get_plan_modules(current_plan),
    }

    return render_template("dashboard.html", company=company, metrics=metrics, recent_entries=recent_entries, membership=membership)


@app.route("/banking")
@login_required
def banking():
    company = current_user.company or Company.query.first()
    if not company:
        return redirect(url_for("add_company"))

    bank_accounts = BankAccount.query.filter_by(company_id=company.id).order_by(BankAccount.name.asc()).all()
    transactions = (
        BankTransaction.query.filter_by(company_id=company.id)
        .order_by(BankTransaction.transaction_date.desc(), BankTransaction.id.desc())
        .limit(20)
        .all()
    )
    total_balance = sum((account.current_balance or 0.0) for account in bank_accounts)
    reconciled = sum(1 for account in bank_accounts if account.last_reconciled_at)
    return render_template(
        "banking.html",
        company=company,
        bank_accounts=bank_accounts,
        transactions=transactions,
        total_balance=total_balance,
        reconciled_accounts=reconciled,
    )


@app.route("/banking/add", methods=["GET", "POST"])
@login_required
def add_bank_account():
    company = current_user.company or Company.query.first()
    if not company:
        return redirect(url_for("add_company"))

    if request.method == "POST":
        # permission: member or admin can add bank accounts
        if not ensure_role_at_least(company, "member"):
            return redirect(url_for("dashboard"))

        name = request.form.get("name", "").strip()
        bank_name = request.form.get("bank_name", "").strip()
        account_number = request.form.get("account_number", "").strip()
        account_type = request.form.get("account_type", "bank").strip() or "bank"
        currency = request.form.get("currency", "XOF").strip().upper() or "XOF"
        opening_balance = float(request.form.get("opening_balance", 0) or 0)

        if not name:
            flash("Le nom du compte bancaire est requis.", "error")
            return render_template("add_bank_account.html", company=company)

        account = BankAccount(
            company_id=company.id,
            name=name,
            bank_name=bank_name,
            account_number=account_number,
            account_type=account_type,
            currency=currency,
            opening_balance=opening_balance,
            current_balance=opening_balance,
            is_active=True,
        )
        db.session.add(account)
        db.session.commit()
        flash("Compte bancaire créé avec succès.", "success")
        return redirect(url_for("banking"))

    return render_template("add_bank_account.html", company=company)


# ----------------- Chart data endpoints -----------------
def get_monthly_revenue_expense_series(company_id: int, months_count: int = 12) -> dict:
    """Revenue and expense totals per calendar month, for the last
    `months_count` months, computed straight from posted journal entry
    lines. Single source of truth shared by the dashboard chart API and the
    ledger-native analytics view."""
    today = datetime.utcnow().date()
    labels = []
    revenue = []
    expenses = []
    months = []
    for i in range(months_count - 1, -1, -1):
        m = (today.month - i - 1) % 12 + 1
        y = today.year + ((today.month - i - 1) // 12)
        months.append((y, m))

    for y, m in months:
        labels.append(f"{y}-{m:02d}")
        start = date(y, m, 1)
        last_day = calendar.monthrange(y, m)[1]
        end = date(y, m, last_day)

        rev_q = (
            db.session.query(func.coalesce(func.sum(JournalEntryLine.credit), 0))
            .select_from(JournalEntryLine)
            .join(JournalEntry, JournalEntryLine.entry_id == JournalEntry.id)
            .join(Account, JournalEntryLine.account_id == Account.id)
            .filter(JournalEntry.company_id == company_id,
                    JournalEntry.status == 'posted',
                    Account.account_class == 'income',
                    JournalEntry.entry_date >= start,
                    JournalEntry.entry_date <= end)
            .scalar()
        ) or 0

        exp_q = (
            db.session.query(func.coalesce(func.sum(JournalEntryLine.debit), 0))
            .select_from(JournalEntryLine)
            .join(JournalEntry, JournalEntryLine.entry_id == JournalEntry.id)
            .join(Account, JournalEntryLine.account_id == Account.id)
            .filter(JournalEntry.company_id == company_id,
                    JournalEntry.status == 'posted',
                    Account.account_class == 'expense',
                    JournalEntry.entry_date >= start,
                    JournalEntry.entry_date <= end)
            .scalar()
        ) or 0

        revenue.append(float(rev_q))
        expenses.append(float(exp_q))

    return {
        'labels': labels,
        'revenue': revenue,
        'expenses': expenses,
    }


def get_ledger_analytics(company_id: int) -> dict:
    """Ledger-native analytics: unlike the upload-a-spreadsheet flow below
    it, this is always available and always reflects the company's actual
    books — sourced from the same account balances /reports and
    /financial-statements already compute, plus Invoice data for
    receivables (the ledger's Clients account isn't broken out per
    customer)."""
    series = get_monthly_revenue_expense_series(company_id)
    summary = get_summary_totals(company_id)

    top_clients_rows = (
        db.session.query(Customer.name, func.coalesce(func.sum(Invoice.total_amount), 0.0))
        .join(Invoice, Invoice.customer_id == Customer.id)
        .filter(Invoice.company_id == company_id, Invoice.status != 'paid')
        .group_by(Customer.id, Customer.name)
        .order_by(func.sum(Invoice.total_amount).desc())
        .limit(5)
        .all()
    )
    top_clients_receivables = [{"name": name, "amount": float(amount)} for name, amount in top_clients_rows]

    active_months_expenses = [e for e in series["expenses"] if e > 0]
    avg_monthly_expense = (sum(active_months_expenses) / len(active_months_expenses)) if active_months_expenses else 0.0
    cash_runway_months = (summary["cash_total"] / avg_monthly_expense) if avg_monthly_expense > 0 else None

    return {
        "monthly": series,
        "top_clients_receivables": top_clients_receivables,
        "cash_total": summary["cash_total"],
        "revenue": summary["income"],
        "expenses": summary["expenses"],
        "net_result": summary["net_result"],
        "avg_monthly_expense": avg_monthly_expense,
        "cash_runway_months": cash_runway_months,
    }


@app.route('/api/charts/revenue')
@login_required
def chart_revenue():
    return get_monthly_revenue_expense_series(current_user.company_id)


@app.route('/api/charts/invoices')
@login_required
def chart_invoices():
    # returns invoice counts by status for current company
    company_id = current_user.company_id
    data = db.session.query(Invoice.status, func.count(Invoice.id)).filter(Invoice.company_id == company_id).group_by(Invoice.status).all()
    result = {status: count for status, count in data}
    return result


# ----------------- CSV export endpoints -----------------
from io import StringIO
import csv
from flask import Response, send_file

@app.route('/export/customers.csv')
@login_required
def export_customers():
    company = current_user.company or Company.query.first()
    if not company:
        return Response('No company', status=404)
    si = StringIO()
    writer = csv.writer(si)
    writer.writerow(['id','name','email','phone','address','created_at'])
    for c in Customer.query.filter_by(company_id=company.id).order_by(Customer.id):
        writer.writerow([c.id, c.name, c.email, c.phone, c.address, c.created_at])
    output = si.getvalue()
    return Response(output, mimetype='text/csv', headers={"Content-Disposition": f"attachment;filename=customers_{company.id}.csv"})


@app.route('/export/suppliers.csv')
@login_required
def export_suppliers():
    company = current_user.company or Company.query.first()
    if not company:
        return Response('No company', status=404)
    si = StringIO()
    writer = csv.writer(si)
    writer.writerow(['id','name','contact_person','email','phone','address','created_at'])
    for s in Supplier.query.filter_by(company_id=company.id).order_by(Supplier.id):
        writer.writerow([s.id, s.name, s.contact_person, s.email, s.phone, s.address, s.created_at])
    output = si.getvalue()
    return Response(output, mimetype='text/csv', headers={"Content-Disposition": f"attachment;filename=suppliers_{company.id}.csv"})


@app.route('/export/invoices.csv')
@login_required
def export_invoices():
    company = current_user.company or Company.query.first()
    if not company:
        return Response('No company', status=404)
    si = StringIO()
    writer = csv.writer(si)
    writer.writerow(['id','invoice_number','customer','issue_date','due_date','total_amount','status','created_at'])
    invoices = (
        db.session.query(Invoice, Customer.name.label('customer_name'))
        .join(Customer, Invoice.customer_id == Customer.id)
        .filter(Invoice.company_id == company.id)
        .order_by(Invoice.id)
        .all()
    )
    for inv, cust_name in invoices:
        writer.writerow([inv.id, inv.invoice_number, cust_name, inv.issue_date, inv.due_date, inv.total_amount, inv.status, inv.created_at])
    output = si.getvalue()
    return Response(output, mimetype='text/csv', headers={"Content-Disposition": f"attachment;filename=invoices_{company.id}.csv"})


@app.route('/export/journal-entries.csv')
@login_required
def export_journal_entries():
    company = current_user.company or Company.query.first()
    if not company:
        return Response('No company', status=404)
    si = StringIO()
    writer = csv.writer(si)
    writer.writerow(['reference', 'journal', 'entry_date', 'status', 'account_code', 'account_name', 'debit', 'credit', 'narration'])
    lines = (
        db.session.query(JournalEntry, Journal.name.label('journal_name'), JournalEntryLine, Account)
        .join(Journal, JournalEntry.journal_id == Journal.id)
        .join(JournalEntryLine, JournalEntryLine.entry_id == JournalEntry.id)
        .join(Account, JournalEntryLine.account_id == Account.id)
        .filter(JournalEntry.company_id == company.id)
        .order_by(JournalEntry.entry_date, JournalEntry.id)
        .all()
    )
    for entry, journal_name, line, account in lines:
        writer.writerow([entry.reference, journal_name, entry.entry_date, entry.status, account.account_code, account.account_name, line.debit, line.credit, line.narration])
    output = si.getvalue()
    return Response(output, mimetype='text/csv', headers={"Content-Disposition": f"attachment;filename=journal_entries_{company.id}.csv"})


@app.route('/export/bank-transactions.csv')
@login_required
def export_bank_transactions():
    company = current_user.company or Company.query.first()
    if not company:
        return Response('No company', status=404)
    si = StringIO()
    writer = csv.writer(si)
    writer.writerow(['bank_account', 'transaction_date', 'reference', 'description', 'amount', 'type', 'counterparty', 'reconciled'])
    rows = (
        db.session.query(BankTransaction, BankAccount.name.label('account_name'))
        .join(BankAccount, BankTransaction.bank_account_id == BankAccount.id)
        .filter(BankTransaction.company_id == company.id)
        .order_by(BankTransaction.transaction_date, BankTransaction.id)
        .all()
    )
    for txn, account_name in rows:
        writer.writerow([account_name, txn.transaction_date, txn.reference, txn.description, txn.amount, txn.transaction_type, txn.counterparty, txn.is_reconciled])
    output = si.getvalue()
    return Response(output, mimetype='text/csv', headers={"Content-Disposition": f"attachment;filename=bank_transactions_{company.id}.csv"})


# ----------------- PDF invoice generation (reportlab) -----------------
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas
from flask import make_response

@app.route('/invoices/<int:invoice_id>/pdf')
@login_required
def invoice_pdf(invoice_id):
    invoice = Invoice.query.get(invoice_id)
    if not invoice or invoice.company_id != (current_user.company.id if current_user.company else None):
        return Response('Invoice not found or access denied', status=404)

    buffer = StringIO()
    # Use a bytes buffer for binary PDF
    from io import BytesIO
    buffer = BytesIO()
    c = canvas.Canvas(buffer, pagesize=A4)
    width, height = A4

    # Header
    c.setFont('Helvetica-Bold', 16)
    c.drawString(20*mm, (height - 20*mm), f"Invoice: {invoice.invoice_number}")
    c.setFont('Helvetica', 10)
    c.drawString(20*mm, (height - 28*mm), f"Issue date: {invoice.issue_date}")
    c.drawString(20*mm, (height - 34*mm), f"Due date: {invoice.due_date}")

    # Company
    comp = invoice.company
    c.setFont('Helvetica-Bold', 12)
    c.drawString(120*mm, (height - 20*mm), comp.name)
    c.setFont('Helvetica', 9)
    c.drawString(120*mm, (height - 26*mm), comp.address or '')
    c.drawString(120*mm, (height - 32*mm), f"Tax ID: {comp.tax_id or '-'}")

    # Customer
    cust = invoice.customer
    c.setFont('Helvetica-Bold', 11)
    c.drawString(20*mm, (height - 44*mm), "Bill to:")
    c.setFont('Helvetica', 10)
    c.drawString(20*mm, (height - 50*mm), cust.name)
    c.drawString(20*mm, (height - 56*mm), cust.address or '')

    # Items header
    c.setFont('Helvetica-Bold', 10)
    y = height - 72*mm
    c.drawString(20*mm, y, 'Description')
    c.drawString(120*mm, y, 'Amount')
    c.line(20*mm, y-2*mm, 190*mm, y-2*mm)

    # Items (we have simple invoice without items in model here; render total)
    c.setFont('Helvetica', 10)
    y -= 8*mm
    c.drawString(20*mm, y, invoice.invoice_type or 'Invoice')
    c.drawRightString(190*mm, y, f"{invoice.total_amount:.2f} {comp.currency}")

    # Total
    y -= 12*mm
    c.setFont('Helvetica-Bold', 11)
    c.drawString(120*mm, y, 'Total:')
    c.drawRightString(190*mm, y, f"{invoice.total_amount:.2f} {comp.currency}")

    c.showPage()
    c.save()
    pdf = buffer.getvalue()
    buffer.close()

    response = make_response(pdf)
    response.headers.set('Content-Type', 'application/pdf')
    response.headers.set('Content-Disposition', f'attachment; filename=invoice_{invoice.invoice_number}.pdf')
    return response


@app.route('/financial-statements/pdf')
@login_required
def financial_statements_pdf():
    company = current_user.company or Company.query.first()
    if not company:
        return Response('No company', status=404)

    statements = get_financial_statement_data(company.id)

    from io import BytesIO
    buffer = BytesIO()
    c = canvas.Canvas(buffer, pagesize=A4)
    width, height = A4
    left = 20 * mm
    right = width - 20 * mm

    def draw_section(title, rows, y):
        c.setFont('Helvetica-Bold', 12)
        c.drawString(left, y, title)
        y -= 7 * mm
        c.setFont('Helvetica', 10)
        for row in rows:
            c.drawString(left + 3 * mm, y, row['label'])
            c.drawRightString(right, y, f"{row['value']:,.0f} {company.currency}".replace(',', ' '))
            y -= 6 * mm
        return y - 4 * mm

    c.setFont('Helvetica-Bold', 16)
    c.drawString(left, height - 20 * mm, f"États financiers OHADA — {company.name}")
    c.setFont('Helvetica', 9)
    c.drawString(left, height - 26 * mm, f"Généré le {datetime.utcnow().strftime('%d/%m/%Y')} · Devise : {company.currency}")

    y = height - 38 * mm
    y = draw_section('Bilan — Actifs', statements['balance_sheet']['assets'], y)
    y = draw_section('Bilan — Passifs', statements['balance_sheet']['liabilities'], y)
    y = draw_section('Bilan — Capitaux propres', statements['balance_sheet']['equity'], y)

    if y < 60 * mm:
        c.showPage()
        y = height - 20 * mm

    y = draw_section('Compte de résultat — Produits', statements['pl']['income'], y)
    y = draw_section('Compte de résultat — Charges', statements['pl']['expenses'], y)
    c.setFont('Helvetica-Bold', 11)
    c.drawString(left, y, 'Résultat net')
    c.drawRightString(right, y, f"{statements['pl']['net_result']:,.0f} {company.currency}".replace(',', ' '))
    y -= 10 * mm

    y = draw_section('Flux de trésorerie', statements['cash_flow'], y)

    c.showPage()
    c.save()
    pdf = buffer.getvalue()
    buffer.close()

    response = make_response(pdf)
    response.headers.set('Content-Type', 'application/pdf')
    response.headers.set('Content-Disposition', f'attachment; filename=etats_financiers_{company.id}.pdf')
    return response


@app.route("/companies")
@login_required
def companies():
    companies = get_user_companies(current_user)
    if not companies and current_user.company:
        companies = [current_user.company]
    return render_template("companies.html", companies=companies)


@app.route("/companies/<int:company_id>/switch")
@login_required
def switch_company(company_id):
    membership = UserCompany.query.filter_by(user_id=current_user.id, company_id=company_id).first()
    if membership is None:
        flash("Vous n'avez pas accès à cette société.", "error")
        return redirect(url_for("companies"))

    current_user.company_id = company_id
    db.session.commit()
    flash("Société active mise à jour.", "success")
    return redirect(url_for("dashboard"))


@app.route("/companies/add", methods=["GET", "POST"])
@login_required
def add_company():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        country = request.form.get("country", "CI").strip()
        currency = request.form.get("currency", "XOF").strip()
        if not name:
            flash("Company name is required.", "error")
            return render_template("add_company.html")

        if not user_can_create_company(current_user):
            plan = current_user.membership_plan if current_user and current_user.membership_plan else get_default_membership_plan()
            flash(f"Votre plan {plan.name if plan else 'Free'} a atteint la limite de sociétés. Passez à un plan supérieur pour créer plus d'entreprises.", "error")
            return redirect(url_for("companies"))

        company = Company(name=name, country=country, currency=currency, ohada_version="SYSCOHADA")
        db.session.add(company)
        db.session.flush()
        add_default_accounts(company)
        ensure_user_company_membership(current_user, company, role="admin")
        current_user.company_id = company.id
        db.session.commit()
        flash("Company created successfully.", "success")
        return redirect(url_for("dashboard"))

    return render_template("add_company.html")


@app.route("/admin/settings", methods=["GET", "POST"])
@login_required
def admin_settings():
    if not current_user.is_platform_admin:
        flash("Seuls les administrateurs peuvent modifier les réglages du produit.", "error")
        return redirect(url_for("dashboard"))

    plans = MembershipPlan.query.order_by(MembershipPlan.price_monthly.asc()).all()
    if request.method == "POST":
        for plan in plans:
            plan_name = request.form.get(f"plan_name_{plan.id}", "").strip()
            display_name = request.form.get(f"plan_display_name_{plan.id}", "").strip()
            price_monthly = float(request.form.get(f"plan_price_monthly_{plan.id}", 0) or 0)
            price_yearly = float(request.form.get(f"plan_price_yearly_{plan.id}", 0) or 0)
            max_companies = int(request.form.get(f"plan_max_companies_{plan.id}", 1) or 1)
            modules = request.form.getlist(f"plan_modules_{plan.id}")
            is_default = request.form.get(f"plan_default_{plan.id}") == "on"
            payment_link = request.form.get(f"plan_payment_link_{plan.id}", "").strip()
            if payment_link and not (payment_link.startswith("http://") or payment_link.startswith("https://")):
                flash(f"Lien de paiement ignoré pour {plan_name or plan.name} : doit commencer par http:// ou https://.", "error")
                payment_link = plan.payment_link or ""
            if not plan_name:
                continue
            plan.name = plan_name
            plan.display_name = display_name or plan_name
            plan.price_monthly = price_monthly
            plan.price_yearly = price_yearly
            plan.max_companies = max_companies
            plan.modules_json = json.dumps(modules or ["accounting", "dashboard"])
            plan.is_default = is_default
            plan.payment_link = payment_link

        for key in [
            "smtp_host",
            "smtp_port",
            "smtp_username",
            "smtp_password",
            "smtp_from_email",
            "openai_api_key",
            "openai_model",
            "contact_notify_email",
        ]:
            value = request.form.get(key, "")
            set_setting(key, value)

        whatsapp_number = request.form.get("whatsapp_number", "").strip()
        set_setting("whatsapp_number", whatsapp_number)

        db.session.commit()
        flash("Les réglages du SaaS ont été mis à jour.", "success")
        return redirect(url_for("admin_settings"))

    settings = {
        "smtp_host": get_setting("smtp_host"),
        "smtp_port": get_setting("smtp_port", "587"),
        "smtp_username": get_setting("smtp_username"),
        "smtp_password": get_setting("smtp_password"),
        "smtp_from_email": get_setting("smtp_from_email"),
        "openai_api_key": get_setting("openai_api_key"),
        "openai_model": get_setting("openai_model", "gpt-4o-mini"),
        "whatsapp_number": get_setting("whatsapp_number"),
        "contact_notify_email": get_setting("contact_notify_email"),
    }
    return render_template("admin_settings.html", plans=plans, settings=settings)


@app.route("/admin/users")
@login_required
def admin_users():
    if not current_user.is_platform_admin:
        flash("Seuls les administrateurs peuvent gérer les utilisateurs.", "error")
        return redirect(url_for("dashboard"))

    users = User.query.order_by(User.created_at.desc()).all()
    plans = MembershipPlan.query.order_by(MembershipPlan.price_monthly.asc()).all()
    return render_template("admin_users.html", users=users, plans=plans)


@app.route("/admin/users/<int:user_id>/plan", methods=["POST"])
@login_required
def admin_set_user_plan(user_id):
    if not current_user.is_platform_admin:
        flash("Seuls les administrateurs peuvent gérer les utilisateurs.", "error")
        return redirect(url_for("dashboard"))

    user = User.query.get_or_404(user_id)
    plan_id = request.form.get("plan_id", "").strip()
    plan = MembershipPlan.query.get(int(plan_id)) if plan_id else None
    user.membership_plan_id = plan.id if plan else None
    db.session.commit()
    flash(f"Plan de {user.name} mis à jour vers {plan.display_name or plan.name if plan else 'Aucun'}.", "success")
    return redirect(url_for("admin_users"))


def require_platform_admin():
    """Guard for admin-only routes below. Returns a redirect Response to
    bounce non-admins, or None if the current user may proceed."""
    if not current_user.is_authenticated or not current_user.is_platform_admin:
        flash("Seuls les administrateurs peuvent accéder à cette page.", "error")
        return redirect(url_for("dashboard"))
    return None


# ----------------- Newsletter: admin subscriber management -----------------
@app.route("/admin/newsletter/subscribers")
@login_required
def admin_newsletter_subscribers():
    guard = require_platform_admin()
    if guard:
        return guard

    q = (request.args.get("q") or "").strip()
    status = (request.args.get("status") or "").strip()

    query = NewsletterSubscriber.query
    if q:
        query = query.filter(NewsletterSubscriber.email.ilike(f"%{q}%"))
    if status in {"subscribed", "unsubscribed"}:
        query = query.filter_by(status=status)

    subscribers = query.order_by(NewsletterSubscriber.created_at.desc()).all()
    total_subscribed = NewsletterSubscriber.query.filter_by(status="subscribed").count()
    total_unsubscribed = NewsletterSubscriber.query.filter_by(status="unsubscribed").count()

    return render_template(
        "admin_newsletter_subscribers.html",
        subscribers=subscribers,
        q=q,
        status=status,
        total_subscribed=total_subscribed,
        total_unsubscribed=total_unsubscribed,
    )


@app.route("/admin/newsletter/subscribers/add", methods=["POST"])
@login_required
def admin_newsletter_add_subscriber():
    guard = require_platform_admin()
    if guard:
        return guard

    email = request.form.get("email", "").strip()
    if not email or not EMAIL_RE.match(email):
        flash("Adresse e-mail invalide.", "error")
        return redirect(url_for("admin_newsletter_subscribers"))

    subscriber, created, reactivated = subscribe_or_reactivate(email, source="admin")
    if created:
        flash(f"{email} ajouté(e) aux abonnés.", "success")
    elif reactivated:
        flash(f"{email} était désabonné(e) — réabonné(e).", "success")
    else:
        flash(f"{email} est déjà abonné(e).", "success")
    return redirect(url_for("admin_newsletter_subscribers"))


@app.route("/admin/newsletter/subscribers/<int:subscriber_id>/unsubscribe", methods=["POST"])
@login_required
def admin_newsletter_unsubscribe_subscriber(subscriber_id):
    guard = require_platform_admin()
    if guard:
        return guard

    subscriber = NewsletterSubscriber.query.get_or_404(subscriber_id)
    subscriber.status = "unsubscribed"
    subscriber.unsubscribed_at = datetime.utcnow()
    db.session.commit()
    flash(f"{subscriber.email} désabonné(e).", "success")
    return redirect(url_for("admin_newsletter_subscribers"))


@app.route("/admin/newsletter/subscribers/<int:subscriber_id>/resubscribe", methods=["POST"])
@login_required
def admin_newsletter_resubscribe_subscriber(subscriber_id):
    guard = require_platform_admin()
    if guard:
        return guard

    subscriber = NewsletterSubscriber.query.get_or_404(subscriber_id)
    subscriber.status = "subscribed"
    subscriber.subscribed_at = datetime.utcnow()
    subscriber.unsubscribed_at = None
    db.session.commit()
    flash(f"{subscriber.email} réabonné(e).", "success")
    return redirect(url_for("admin_newsletter_subscribers"))


@app.route("/admin/newsletter/subscribers/<int:subscriber_id>/delete", methods=["POST"])
@login_required
def admin_newsletter_delete_subscriber(subscriber_id):
    guard = require_platform_admin()
    if guard:
        return guard

    subscriber = NewsletterSubscriber.query.get_or_404(subscriber_id)
    email = subscriber.email
    NewsletterDelivery.query.filter_by(subscriber_id=subscriber.id).delete()
    db.session.delete(subscriber)
    db.session.commit()
    flash(f"{email} supprimé(e) définitivement.", "success")
    return redirect(url_for("admin_newsletter_subscribers"))


@app.route("/admin/newsletter/subscribers/export.csv")
@login_required
def admin_newsletter_export_subscribers():
    guard = require_platform_admin()
    if guard:
        return guard

    si = StringIO()
    writer = csv.writer(si)
    writer.writerow(["email", "status", "source", "subscribed_at", "unsubscribed_at", "created_at"])
    for s in NewsletterSubscriber.query.order_by(NewsletterSubscriber.id).all():
        writer.writerow([s.email, s.status, s.source, s.subscribed_at, s.unsubscribed_at, s.created_at])
    output = si.getvalue()
    return Response(output, mimetype="text/csv", headers={"Content-Disposition": "attachment;filename=newsletter_subscribers.csv"})


# ----------------- Newsletter: admin campaign composer -----------------
@app.route("/admin/newsletter/campaigns")
@login_required
def admin_newsletter_campaigns():
    guard = require_platform_admin()
    if guard:
        return guard

    campaigns = Newsletter.query.order_by(Newsletter.created_at.desc()).all()
    return render_template("admin_newsletter_campaigns.html", campaigns=campaigns)


@app.route("/admin/newsletter/campaigns/new", methods=["GET", "POST"])
@login_required
def admin_newsletter_new_campaign():
    guard = require_platform_admin()
    if guard:
        return guard

    if request.method == "POST":
        subject = request.form.get("subject", "").strip()
        content = request.form.get("content", "").strip()
        if not subject or not content:
            flash("Le sujet et le contenu sont requis.", "error")
            return render_template("admin_newsletter_compose.html", campaign=None, subject=subject, content=content)

        campaign = Newsletter(subject=subject, content=content, status="draft", created_by=current_user.id)
        db.session.add(campaign)
        db.session.commit()
        flash("Brouillon enregistré.", "success")
        return redirect(url_for("admin_newsletter_edit_campaign", campaign_id=campaign.id))

    return render_template("admin_newsletter_compose.html", campaign=None, subject="", content="")


@app.route("/admin/newsletter/campaigns/<int:campaign_id>/edit", methods=["GET", "POST"])
@login_required
def admin_newsletter_edit_campaign(campaign_id):
    guard = require_platform_admin()
    if guard:
        return guard

    campaign = Newsletter.query.get_or_404(campaign_id)

    if request.method == "POST":
        if campaign.status not in {"draft", "scheduled"}:
            flash("Cette newsletter a déjà été envoyée et ne peut plus être modifiée.", "error")
            return redirect(url_for("admin_newsletter_campaigns"))

        subject = request.form.get("subject", "").strip()
        content = request.form.get("content", "").strip()
        if not subject or not content:
            flash("Le sujet et le contenu sont requis.", "error")
            return render_template("admin_newsletter_compose.html", campaign=campaign, subject=subject, content=content)

        campaign.subject = subject
        campaign.content = content
        db.session.commit()
        flash("Brouillon mis à jour.", "success")
        return redirect(url_for("admin_newsletter_edit_campaign", campaign_id=campaign.id))

    return render_template("admin_newsletter_compose.html", campaign=campaign, subject=campaign.subject, content=campaign.content)


@app.route("/admin/newsletter/campaigns/<int:campaign_id>/preview")
@login_required
def admin_newsletter_preview_campaign(campaign_id):
    guard = require_platform_admin()
    if guard:
        return guard

    campaign = Newsletter.query.get_or_404(campaign_id)
    sample_unsubscribe_url = url_for("newsletter_unsubscribe", token="apercu", _external=True)
    rendered_html = build_newsletter_html(campaign.subject, campaign.content, sample_unsubscribe_url)
    return render_template("admin_newsletter_preview.html", campaign=campaign, rendered_html=rendered_html)


@app.route("/admin/newsletter/campaigns/<int:campaign_id>/test-send", methods=["POST"])
@login_required
def admin_newsletter_test_send(campaign_id):
    guard = require_platform_admin()
    if guard:
        return guard

    campaign = Newsletter.query.get_or_404(campaign_id)
    test_email = request.form.get("test_email", "").strip() or current_user.email

    sample_unsubscribe_url = url_for("newsletter_unsubscribe", token="apercu", _external=True)
    html_body = build_newsletter_html(campaign.subject, campaign.content, sample_unsubscribe_url)
    text_body = build_newsletter_text(campaign.content, sample_unsubscribe_url)
    ok, error = send_email_multipart(test_email, f"[TEST] {campaign.subject}", text_body, html_body)

    if ok:
        flash(f"E-mail de test envoyé à {test_email}.", "success")
    else:
        flash(f"Échec de l'envoi de test : {error}", "error")
    return redirect(url_for("admin_newsletter_edit_campaign", campaign_id=campaign.id))


@app.route("/admin/newsletter/campaigns/<int:campaign_id>/schedule", methods=["POST"])
@login_required
def admin_newsletter_schedule_campaign(campaign_id):
    guard = require_platform_admin()
    if guard:
        return guard

    campaign = Newsletter.query.get_or_404(campaign_id)
    if campaign.status not in {"draft", "scheduled"}:
        flash("Cette newsletter a déjà été envoyée.", "error")
        return redirect(url_for("admin_newsletter_campaigns"))

    date_str = request.form.get("date", "").strip()
    time_str = request.form.get("time", "").strip()
    tz_name = request.form.get("timezone", "UTC").strip() or "UTC"

    if not date_str or not time_str:
        flash("Merci de renseigner une date et une heure.", "error")
        return redirect(url_for("admin_newsletter_edit_campaign", campaign_id=campaign.id))

    try:
        from zoneinfo import ZoneInfo
        local_dt = datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M")
        local_dt = local_dt.replace(tzinfo=ZoneInfo(tz_name))
        scheduled_utc = local_dt.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
    except Exception:
        flash("Date, heure ou fuseau horaire invalide.", "error")
        return redirect(url_for("admin_newsletter_edit_campaign", campaign_id=campaign.id))

    campaign.scheduled_at = scheduled_utc
    campaign.timezone = tz_name
    campaign.status = "scheduled"
    campaign.error_message = ""
    db.session.commit()
    flash(f"Newsletter programmée pour le {date_str} à {time_str} ({tz_name}).", "success")
    return redirect(url_for("admin_newsletter_campaigns"))


@app.route("/admin/newsletter/campaigns/<int:campaign_id>/send-now", methods=["POST"])
@login_required
def admin_newsletter_send_now(campaign_id):
    guard = require_platform_admin()
    if guard:
        return guard

    campaign = Newsletter.query.get_or_404(campaign_id)
    if campaign.status not in {"draft", "scheduled"}:
        flash("Cette newsletter a déjà été envoyée.", "error")
        return redirect(url_for("admin_newsletter_campaigns"))

    campaign.scheduled_at = datetime.utcnow()
    campaign.timezone = "UTC"
    campaign.status = "scheduled"
    db.session.commit()

    # Process immediately for instant feedback, using the exact same code
    # path the cron job uses — no separate "send now" logic to keep in sync.
    process_scheduled_newsletters()
    db.session.refresh(campaign)
    if campaign.status == "sent":
        flash("Newsletter envoyée.", "success")
    else:
        flash(f"Échec de l'envoi : {campaign.error_message or 'voir le journal de livraison.'}", "error")
    return redirect(url_for("admin_newsletter_campaigns"))


@app.route("/admin/newsletter/campaigns/<int:campaign_id>/cancel", methods=["POST"])
@login_required
def admin_newsletter_cancel_campaign(campaign_id):
    guard = require_platform_admin()
    if guard:
        return guard

    campaign = Newsletter.query.get_or_404(campaign_id)
    if campaign.status != "scheduled":
        flash("Seule une newsletter programmée peut être annulée.", "error")
        return redirect(url_for("admin_newsletter_campaigns"))

    campaign.status = "draft"
    campaign.scheduled_at = None
    db.session.commit()
    flash("Programmation annulée — la newsletter repasse en brouillon.", "success")
    return redirect(url_for("admin_newsletter_campaigns"))


@app.route("/admin/newsletter/campaigns/<int:campaign_id>/delete", methods=["POST"])
@login_required
def admin_newsletter_delete_campaign(campaign_id):
    guard = require_platform_admin()
    if guard:
        return guard

    campaign = Newsletter.query.get_or_404(campaign_id)
    if campaign.status in {"sending"}:
        flash("Impossible de supprimer une newsletter en cours d'envoi.", "error")
        return redirect(url_for("admin_newsletter_campaigns"))

    db.session.delete(campaign)
    db.session.commit()
    flash("Newsletter supprimée.", "success")
    return redirect(url_for("admin_newsletter_campaigns"))


@app.route("/admin/newsletter/campaigns/<int:campaign_id>/deliveries")
@login_required
def admin_newsletter_deliveries(campaign_id):
    guard = require_platform_admin()
    if guard:
        return guard

    campaign = Newsletter.query.get_or_404(campaign_id)
    deliveries = (
        NewsletterDelivery.query.filter_by(newsletter_id=campaign.id)
        .order_by(NewsletterDelivery.created_at.desc())
        .all()
    )
    return render_template("admin_newsletter_deliveries.html", campaign=campaign, deliveries=deliveries)


# ----------------- Cron jobs -----------------
CRON_JOBS_REGISTRY = [
    {
        "name": "newsletters",
        "label": "Traiter les newsletters programmées",
        "description": "Envoie les newsletters dont l'heure programmée est arrivée aux abonnés actifs. Limité à une exécution quotidienne (plan Vercel Hobby) — utilisez « Exécuter maintenant » pour un envoi plus rapide.",
        "schedule": "0 8 * * * (quotidien, 08:00 UTC)",
        "endpoint": "/cron/newsletters",
    },
]


@app.route("/admin/cron-jobs")
@login_required
def admin_cron_jobs():
    guard = require_platform_admin()
    if guard:
        return guard

    runs_by_job = {}
    for job in CRON_JOBS_REGISTRY:
        runs_by_job[job["name"]] = (
            CronJobRun.query.filter_by(job_name=job["name"])
            .order_by(CronJobRun.started_at.desc())
            .limit(10)
            .all()
        )

    return render_template("admin_cron_jobs.html", jobs=CRON_JOBS_REGISTRY, runs_by_job=runs_by_job)


@app.route("/admin/cron-jobs/newsletters/run", methods=["POST"])
@login_required
def admin_cron_jobs_run_newsletters():
    guard = require_platform_admin()
    if guard:
        return guard

    summary = process_scheduled_newsletters()
    flash(
        f"Exécution terminée : {summary['processed_newsletters']} newsletter(s) traitée(s), "
        f"{summary['emails_sent']} envoi(s) réussi(s), {summary['emails_failed']} échec(s).",
        "success",
    )
    return redirect(url_for("admin_cron_jobs"))


@app.route("/cron/newsletters")
def cron_newsletters():
    """Appelée par une tâche planifiée de cPanel avec l'en-tête
    `Authorization: Bearer <CRON_SECRET>`. Sans le bon secret, la demande est refusée."""
    secret = os.getenv("CRON_SECRET", "")
    auth_header = request.headers.get("Authorization", "")
    if not secret or auth_header != f"Bearer {secret}":
        return jsonify({"error": "unauthorized"}), 401

    summary = process_scheduled_newsletters()
    return jsonify(summary), 200


@app.route('/team')
@login_required
def team():
    company = current_user.company or Company.query.first()
    if not company:
        return redirect(url_for('add_company'))
    # only admins may manage team
    if not ensure_role_at_least(company, 'admin'):
        return redirect(url_for('dashboard'))

    members = UserCompany.query.filter_by(company_id=company.id).order_by(UserCompany.created_at.asc()).all()
    invitations = CompanyInvitation.query.filter_by(company_id=company.id).order_by(CompanyInvitation.invited_at.desc()).all()
    return render_template('team.html', company=company, members=members, invitations=invitations)


@app.route('/team/invitations/<int:inv_id>/cancel', methods=['POST'])
@login_required
def cancel_invitation(inv_id):
    company = current_user.company or Company.query.first()
    if not company:
        return redirect(url_for('add_company'))
    if not ensure_role_at_least(company, 'admin'):
        return redirect(url_for('dashboard'))

    inv = CompanyInvitation.query.filter_by(id=inv_id, company_id=company.id).first()
    if not inv:
        flash('Invitation non trouvée.', 'error')
        return redirect(url_for('team'))
    inv.status = 'revoked'
    db.session.add(inv)
    db.session.commit()
    flash('Invitation annulée.', 'success')
    return redirect(url_for('team'))


@app.route('/team/members/<int:membership_id>/approve', methods=['POST'])
@login_required
def approve_member(membership_id):
    company = current_user.company or Company.query.first()
    if not company:
        return redirect(url_for('add_company'))
    if not ensure_role_at_least(company, 'admin'):
        return redirect(url_for('dashboard'))

    m = UserCompany.query.filter_by(id=membership_id, company_id=company.id).first()
    if not m:
        flash('Membre non trouvé.', 'error')
        return redirect(url_for('team'))
    m.is_active = True
    db.session.add(m)
    # update any linked invitation
    inv = CompanyInvitation.query.filter_by(company_id=company.id, email=(m.user.email if m.user else None), status='requested').first()
    if inv:
        inv.status = 'accepted'
        inv.accepted_at = datetime.utcnow()
        db.session.add(inv)
    db.session.commit()
    flash('Membre approuvé et activé.', 'success')
    return redirect(url_for('team'))


@app.route('/team/members/<int:membership_id>/remove', methods=['POST'])
@login_required
def remove_member(membership_id):
    company = current_user.company or Company.query.first()
    if not company:
        return redirect(url_for('add_company'))
    if not ensure_role_at_least(company, 'admin'):
        return redirect(url_for('dashboard'))

    m = UserCompany.query.filter_by(id=membership_id, company_id=company.id).first()
    if not m:
        flash('Membre non trouvé.', 'error')
        return redirect(url_for('team'))
    # prevent removing self
    if m.user_id == current_user.id:
        flash('Vous ne pouvez pas vous retirer vous-même.', 'error')
        return redirect(url_for('team'))
    db.session.delete(m)
    db.session.commit()
    flash('Membre retiré.', 'success')
    return redirect(url_for('team'))


@app.route('/team/members/<int:membership_id>/change_role', methods=['POST'])
@login_required
def change_member_role(membership_id):
    company = current_user.company or Company.query.first()
    if not company:
        return redirect(url_for('add_company'))
    if not ensure_role_at_least(company, 'admin'):
        return redirect(url_for('dashboard'))

    new_role = (request.form.get('role') or '').strip().lower()
    if new_role not in {'admin', 'member', 'readonly'}:
        flash('Rôle invalide.', 'error')
        return redirect(url_for('team'))
    m = UserCompany.query.filter_by(id=membership_id, company_id=company.id).first()
    if not m:
        flash('Membre non trouvé.', 'error')
        return redirect(url_for('team'))
    m.role = new_role
    db.session.add(m)
    db.session.commit()
    flash('Rôle mis à jour.', 'success')
    return redirect(url_for('team'))


@app.route('/team/invite', methods=['POST'])
@login_required
def invite_member():
    company = current_user.company or Company.query.first()
    if not company:
        return redirect(url_for('add_company'))
    if not ensure_role_at_least(company, 'admin'):
        return redirect(url_for('dashboard'))

    email = (request.form.get('email') or '').strip().lower()
    role = (request.form.get('role') or 'member').strip().lower()
    if not email:
        flash('Email de l’invité requis.', 'error')
        return redirect(url_for('team'))

    token = secrets.token_urlsafe(24)
    expires = datetime.utcnow() + timedelta(days=7)
    inv = CompanyInvitation(email=email, company_id=company.id, role=role, invited_by=current_user.id, token=token, expires_at=expires)
    db.session.add(inv)
    db.session.commit()
    invite_link = url_for('invite_accept', token=token, _external=True)

    # Try to send email if SMTP configured, otherwise show the link in the UI (fallback)
    sent = send_email(
        email,
        f"Invitation à rejoindre {company.name} sur OHADA360",
        f"Vous avez été invité(e) à rejoindre la société {company.name} sur OHADA360. Pour accepter, suivez ce lien:\n\n{invite_link}\n\nCe lien expire le {inv.expires_at}.",
    )

    if sent:
        flash(f"Invitation envoyée par e-mail à {email}.", 'success')
    else:
        flash(f"Invitation créée pour {email}. Lien d'acceptation (fallback) : {invite_link}", 'success')
    return redirect(url_for('team'))


@app.route('/invite/accept', methods=['GET'])
def invite_accept():
    token = request.args.get('token')
    if not token:
        flash('Token d’invitation manquant.', 'error')
        return redirect(url_for('index'))
    inv = CompanyInvitation.query.filter_by(token=token).first()
    if not inv:
        flash('Invitation invalide.', 'error')
        return redirect(url_for('index'))
    if inv.status != 'pending':
        flash('Invitation déjà utilisée ou annulée.', 'error')
        return redirect(url_for('index'))
    if inv.expires_at and inv.expires_at < datetime.utcnow():
        inv.status = 'expired'
        db.session.add(inv)
        db.session.commit()
        flash('Invitation expirée.', 'error')
        return redirect(url_for('index'))

    existing = User.query.filter_by(email=inv.email).first()
    # if logged in and matches invited email, create a PENDING membership request (requires admin approval)
    if current_user.is_authenticated and current_user.email.lower() == inv.email.lower():
        # create membership record but mark inactive pending admin approval
        ensure_user_company_membership(current_user, inv.company, role=inv.role or 'member')
        m = UserCompany.query.filter_by(user_id=current_user.id, company_id=inv.company.id).first()
        if m:
            m.is_active = False
            db.session.add(m)
        inv.status = 'requested'
        inv.accepted_at = datetime.utcnow()
        db.session.add(inv)
        db.session.commit()
        flash("Demande d'accès envoyée. En attente de validation par l'administrateur de la société.", 'success')
        return redirect(url_for('dashboard'))

    return render_template('invite_accept.html', invitation=inv, existing_user=bool(existing))


@app.route("/accounts")
@login_required
def accounts():
    company = current_user.company or Company.query.first()
    if company is None:
        return redirect(url_for("add_company"))

    account_list = Account.query.filter_by(company_id=company.id).order_by(Account.account_code).all()
    return render_template("accounts.html", company=company, accounts=account_list)


@app.route("/accounts/add", methods=["GET", "POST"])
@login_required
def add_account():
    company = current_user.company or Company.query.first()
    if request.method == "POST":
        # permission: member or admin can create accounts
        if not ensure_role_at_least(company, "member"):
            return redirect(url_for("dashboard"))

        code = request.form.get("account_code", "").strip()
        name = request.form.get("account_name", "").strip()
        account_class = request.form.get("account_class", "asset").strip()
        account_type = request.form.get("account_type", "current_asset").strip()
        normal_balance = request.form.get("normal_balance", "debit").strip()
        description = request.form.get("description", "")
        if not code or not name:
            flash("Le code et le nom du compte sont requis.", "error")
            return render_template("add_account.html", company=company)

        if Account.query.filter_by(company_id=company.id, account_code=code).first():
            flash("Ce code compte existe déjà pour cette société.", "error")
            return render_template("add_account.html", company=company)

        account = Account(
            company_id=company.id,
            account_code=code,
            account_name=name,
            account_class=account_class,
            account_type=account_type,
            normal_balance=normal_balance,
            country=company.country,
            ohada_version=company.ohada_version,
            description=description,
        )
        db.session.add(account)
        db.session.commit()
        flash("Compte créé avec succès.", "success")
        return redirect(url_for("accounts"))

    return render_template("add_account.html", company=company)


@app.route("/journals")
@login_required
def journals():
    company = current_user.company or Company.query.first()
    journal_list = Journal.query.filter_by(company_id=company.id).order_by(Journal.code).all() if company else []
    return render_template("journals.html", company=company, journals=journal_list)


@app.route("/journal_entries", methods=["GET", "POST"])
@login_required
def journal_entries():
    company = current_user.company or Company.query.first()
    if not company:
        return redirect(url_for("add_company"))

    if request.method == "POST":
        # permission: only member or admin can post journal entries
        if not ensure_role_at_least(company, "member"):
            return redirect(url_for("dashboard"))

        journal_id = request.form.get("journal_id", type=int)
        reference = request.form.get("reference", "").strip()
        description = request.form.get("description", "").strip()
        account_ids = request.form.getlist("account_id[]")
        debits = request.form.getlist("debit[]")
        credits = request.form.getlist("credit[]")

        if not journal_id or not reference:
            flash("Le journal et la référence sont requis.", "error")
            return redirect(url_for("journal_entries"))

        total_debit = sum(float(value or 0) for value in debits)
        total_credit = sum(float(value or 0) for value in credits)

        if abs(total_debit - total_credit) > 0.01:
            flash("Échec de la validation en partie double : les débits doivent égaler les crédits.", "error")
            return redirect(url_for("journal_entries"))

        entry = JournalEntry(
            company_id=company.id,
            journal_id=journal_id,
            entry_date=datetime.utcnow().date(),
            reference=reference,
            description=description,
            document_type="manual",
            status="posted",
            created_by=current_user.name,
            posted_at=datetime.utcnow(),
        )
        db.session.add(entry)
        db.session.flush()

        for account_id, debit, credit in zip(account_ids, debits, credits):
            if not account_id:
                continue
            db.session.add(
                JournalEntryLine(
                    entry_id=entry.id,
                    account_id=int(account_id),
                    debit=float(debit or 0),
                    credit=float(credit or 0),
                    narration=description,
                )
            )

        db.session.commit()
        flash("Écriture comptable publiée avec succès.", "success")
        return redirect(url_for("journal_entries"))

    entries = JournalEntry.query.filter_by(company_id=company.id).order_by(JournalEntry.created_at.desc()).all()
    journals = Journal.query.filter_by(company_id=company.id).all()
    accounts_list = Account.query.filter_by(company_id=company.id).order_by(Account.account_code).all()
    accounts_json = json.dumps([
        {"id": a.id, "code": a.account_code, "name": a.account_name} for a in accounts_list
    ]).replace("</", "<\\/")
    return render_template(
        "journal_entries.html",
        company=company,
        entries=entries,
        journals=journals,
        accounts=accounts_list,
        accounts_json=accounts_json,
    )


@app.route("/customers")
@login_required
def customers():
    company = current_user.company or Company.query.first()
    if not company:
        return render_template("customers.html", company=None, customers=[])

    q = request.args.get('q', '').strip()
    query = Customer.query.filter_by(company_id=company.id)
    if q:
        like_q = f"%{q}%"
        query = query.filter((Customer.name.ilike(like_q)) | (Customer.email.ilike(like_q)) | (Customer.phone.ilike(like_q)))

    customer_list = query.order_by(Customer.name).all()
    return render_template("customers.html", company=company, customers=customer_list, q=q)


@app.route("/customers/add", methods=["GET", "POST"])
@login_required
def add_customer():
    company = current_user.company or Company.query.first()
    if request.method == "POST":
        # permission: member or admin can add customers
        if not ensure_role_at_least(company, "member"):
            return redirect(url_for("dashboard"))

        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip()
        phone = request.form.get("phone", "").strip()
        address = request.form.get("address", "").strip()
        if not name:
            flash("Le nom du client est requis.", "error")
            return render_template("add_customer.html", company=company)

        customer = Customer(company_id=company.id, name=name, email=email, phone=phone, address=address)
        db.session.add(customer)
        db.session.commit()
        flash("Client créé avec succès.", "success")
        return redirect(url_for("customers"))

    return render_template("add_customer.html", company=company)


@app.route("/suppliers")
@login_required
def suppliers():
    company = current_user.company or Company.query.first()
    if not company:
        return render_template("suppliers.html", company=None, suppliers=[])

    q = request.args.get('q', '').strip()
    query = Supplier.query.filter_by(company_id=company.id)
    if q:
        like_q = f"%{q}%"
        query = query.filter((Supplier.name.ilike(like_q)) | (Supplier.contact_person.ilike(like_q)) | (Supplier.email.ilike(like_q)))

    supplier_list = query.order_by(Supplier.name).all()
    return render_template("suppliers.html", company=company, suppliers=supplier_list, q=q)


@app.route("/suppliers/add", methods=["GET", "POST"])
@login_required
def add_supplier():
    company = current_user.company or Company.query.first()
    if request.method == "POST":
        # permission: member or admin can add suppliers
        if not ensure_role_at_least(company, "member"):
            return redirect(url_for("dashboard"))

        name = request.form.get("name", "").strip()
        contact_person = request.form.get("contact_person", "").strip()
        email = request.form.get("email", "").strip()
        phone = request.form.get("phone", "").strip()
        address = request.form.get("address", "").strip()
        if not name:
            flash("Le nom du fournisseur est requis.", "error")
            return render_template("add_supplier.html", company=company)

        supplier = Supplier(company_id=company.id, name=name, contact_person=contact_person, email=email, phone=phone, address=address)
        db.session.add(supplier)
        db.session.commit()
        flash("Fournisseur créé avec succès.", "success")
        return redirect(url_for("suppliers"))

    return render_template("add_supplier.html", company=company)


@app.route("/invoices", methods=["GET", "POST"])
@login_required
def invoices():
    company = current_user.company or Company.query.first()
    if not company:
        return redirect(url_for("add_company"))

    # creation via POST
    if request.method == "POST":
        # permission: member or admin can create invoices
        if not ensure_role_at_least(company, "member"):
            return redirect(url_for("dashboard"))

        customer_id = request.form.get("customer_id", type=int)
        invoice_number = request.form.get("invoice_number", "").strip()
        issue_date = request.form.get("issue_date")
        due_date = request.form.get("due_date")
        total_amount = float(request.form.get("total_amount", 0) or 0)
        if not customer_id or not invoice_number:
            flash("Le client et le numéro de facture sont requis.", "error")
            return redirect(url_for("invoices"))
        if total_amount <= 0:
            flash("Le montant total de la facture doit être positif.", "error")
            return redirect(url_for("invoices"))

        invoice = Invoice(
            company_id=company.id,
            customer_id=customer_id,
            invoice_number=invoice_number,
            issue_date=datetime.strptime(issue_date, "%Y-%m-%d").date() if issue_date else datetime.utcnow().date(),
            due_date=datetime.strptime(due_date, "%Y-%m-%d").date() if due_date else datetime.utcnow().date(),
            total_amount=total_amount,
            status="draft",
            invoice_type="invoice",
        )
        db.session.add(invoice)
        db.session.commit()
        flash("Facture créée en mode brouillon.", "success")
        return redirect(url_for("invoices"))

    # filters
    q = request.args.get('q', '').strip()
    status = request.args.get('status', '').strip()
    date_from = request.args.get('from', '').strip()
    date_to = request.args.get('to', '').strip()

    query = Invoice.query.filter_by(company_id=company.id)
    if q:
        like_q = f"%{q}%"
        query = query.join(Customer).filter((Invoice.invoice_number.ilike(like_q)) | (Customer.name.ilike(like_q)))
    if status:
        query = query.filter(Invoice.status == status)
    if date_from:
        try:
            df = datetime.strptime(date_from, "%Y-%m-%d").date()
            query = query.filter(Invoice.issue_date >= df)
        except Exception:
            pass
    if date_to:
        try:
            dt = datetime.strptime(date_to, "%Y-%m-%d").date()
            query = query.filter(Invoice.issue_date <= dt)
        except Exception:
            pass

    invoice_list = query.order_by(Invoice.issue_date.desc()).all()
    customers_list = Customer.query.filter_by(company_id=company.id).all()
    return render_template("invoices.html", company=company, invoices=invoice_list, customers=customers_list, q=q, status=status, from_date=date_from, to_date=date_to)


@app.route("/payments", methods=["GET", "POST"])
@login_required
def payments():
    company = current_user.company or Company.query.first()
    if not company:
        return redirect(url_for("add_company"))

    if request.method == "POST":
        # permission: member or admin can record payments
        if not ensure_role_at_least(company, "member"):
            return redirect(url_for("dashboard"))

        amount = float(request.form.get("amount", 0) or 0)
        invoice_id = request.form.get("invoice_id", type=int)
        customer_id = request.form.get("customer_id", type=int)
        if amount <= 0:
            flash("Le montant du paiement doit être supérieur à zéro.", "error")
            return redirect(url_for("payments"))
        payment = Payment(company_id=company.id, invoice_id=invoice_id, customer_id=customer_id, amount=amount, payment_method="bank")
        db.session.add(payment)
        db.session.commit()
        flash("Paiement enregistré.", "success")
        return redirect(url_for("payments"))

    payment_list = Payment.query.filter_by(company_id=company.id).order_by(Payment.payment_date.desc()).all()
    invoices_list = Invoice.query.filter_by(company_id=company.id).all()
    customers_list = Customer.query.filter_by(company_id=company.id).all()
    invoices_by_id = {invoice.id: invoice for invoice in invoices_list}
    customers_by_id = {customer.id: customer for customer in customers_list}
    return render_template(
        "payments.html",
        company=company,
        payments=payment_list,
        invoices=invoices_list,
        customers=customers_list,
        invoices_by_id=invoices_by_id,
        customers_by_id=customers_by_id,
    )


def get_account_statement_balances(company_id: int):
    accounts = Account.query.filter_by(company_id=company_id).order_by(Account.account_code).all()
    balances = {}
    for account in accounts:
        debit = (
            db.session.query(func.coalesce(func.sum(JournalEntryLine.debit), 0.0))
            .join(JournalEntry, JournalEntryLine.entry_id == JournalEntry.id)
            .filter(
                JournalEntry.company_id == company_id,
                JournalEntry.status == "posted",
                JournalEntryLine.account_id == account.id,
            )
            .scalar()
            or 0.0
        )
        credit = (
            db.session.query(func.coalesce(func.sum(JournalEntryLine.credit), 0.0))
            .join(JournalEntry, JournalEntryLine.entry_id == JournalEntry.id)
            .filter(
                JournalEntry.company_id == company_id,
                JournalEntry.status == "posted",
                JournalEntryLine.account_id == account.id,
            )
            .scalar()
            or 0.0
        )
        if account.account_class == "asset":
            balance = float(debit) - float(credit)
        elif account.account_class in {"liability", "equity", "income"}:
            balance = float(credit) - float(debit)
        elif account.account_class == "expense":
            balance = float(debit) - float(credit)
        else:
            balance = 0.0
        balances[account.id] = balance

    return accounts, balances


def compute_equity_breakdown(accounts, balances) -> dict:
    """Single source of truth for 'Total Capitaux Propres': ledger equity
    accounts (Capital, Réserves, ...) plus the current period's Résultat net
    (Produits - Charges), computed purely from posted journal entry lines.
    Used by every page that totals equity (dashboard, /reports,
    /financial-statements) so they never diverge."""
    equity_accounts_total = sum(balances.get(a.id, 0.0) for a in accounts if a.account_class == "equity")
    income_total = sum(balances.get(a.id, 0.0) for a in accounts if a.account_class == "income")
    expense_total = sum(balances.get(a.id, 0.0) for a in accounts if a.account_class == "expense")
    net_result = income_total - expense_total
    return {
        "equity_accounts_total": equity_accounts_total,
        "income_total": income_total,
        "expense_total": expense_total,
        "net_result": net_result,
        "total": equity_accounts_total + net_result,
    }


def verify_balance_sheet(company_id: int):
    """Assert the fundamental accounting identity: Total Actifs = Total
    Passifs + Total Capitaux Propres (incl. net income). Every account
    balance here is computed purely from posted double-entry journal lines
    (get_account_statement_balances no longer special-cases any account), so
    this holds for any data posted through normal balanced-entry flows."""
    accounts, balances = get_account_statement_balances(company_id)
    assets = sum(balances.get(a.id, 0.0) for a in accounts if a.account_class == "asset")
    liabilities = sum(balances.get(a.id, 0.0) for a in accounts if a.account_class == "liability")
    equity = compute_equity_breakdown(accounts, balances)["total"]
    delta = abs(assets - (liabilities + equity))
    return (delta <= 0.01, delta)


def get_summary_totals(company_id: int):
    accounts, balances = get_account_statement_balances(company_id)
    asset_total = sum(balances.get(account.id, 0.0) for account in accounts if account.account_class == "asset")
    liability_total = sum(balances.get(account.id, 0.0) for account in accounts if account.account_class == "liability")
    equity = compute_equity_breakdown(accounts, balances)
    net_result = equity["net_result"]
    cash_total = sum(balances.get(account.id, 0.0) for account in accounts if account.account_type in {"cash", "bank"})
    vat_due = (
        db.session.query(func.coalesce(func.sum(JournalEntryLine.credit), 0.0))
        .select_from(JournalEntryLine)
        .join(JournalEntry, JournalEntryLine.entry_id == JournalEntry.id)
        .join(Account, JournalEntryLine.account_id == Account.id)
        .filter(
            JournalEntry.company_id == company_id,
            JournalEntry.status == "posted",
            Account.account_code == "4431",
        )
        .scalar()
        or 0.0
    )

    return {
        "assets": asset_total,
        "liabilities": liability_total,
        "equity": equity["total"],
        "income": equity["income_total"],
        "expenses": equity["expense_total"],
        "net_result": net_result,
        "cash_total": cash_total,
        "vat_due": vat_due,
        "working_capital": asset_total - liability_total,
        "margin_rate": ((net_result / equity["income_total"]) * 100) if equity["income_total"] else 0.0,
    }


def get_financial_statement_data(company_id: int):
    company = Company.query.get(company_id)
    if not company:
        return {"balance_sheet": {"assets": [], "liabilities": [], "equity": []}, "pl": {"income": [], "expenses": []}, "cash_flow": [], "close_checklist": []}

    accounts, account_balances = get_account_statement_balances(company_id)

    def account_value(account_class, selectors=None):
        total = 0.0
        for account in accounts:
            if account.account_class != account_class:
                continue
            if selectors and account.account_type not in selectors:
                continue
            total += account_balances.get(account.id, 0.0)
        return total

    cash_and_bank = account_value("asset", {"cash", "bank"})
    receivables = account_value("asset", {"receivable"})
    fixed_assets = account_value("asset", {"fixed_asset", "non_current_asset"})
    other_assets = account_value("asset", {"tax_recoverable"})
    total_assets = account_value("asset")

    suppliers_liability = account_value("liability", {"current_liability", "payable"})
    vat_liability = account_value("liability", {"tax"})
    total_liabilities = account_value("liability")
    other_liabilities = total_liabilities - suppliers_liability - vat_liability

    equity = compute_equity_breakdown(accounts, account_balances)

    balance_sheet = {
        "assets": [
            {"label": "Trésorerie (Caisse + Banques)", "value": cash_and_bank},
            {"label": "Clients / créances", "value": receivables},
            {"label": "Immobilisations", "value": fixed_assets},
            {"label": "Autres actifs (TVA récupérable, etc.)", "value": other_assets},
            {"label": "Total actifs", "value": total_assets},
        ],
        "liabilities": [
            {"label": "Dettes fournisseurs", "value": suppliers_liability},
            {"label": "TVA à payer (État, TVA facturée)", "value": vat_liability},
            {"label": "Autres passifs", "value": other_liabilities},
            {"label": "Total passifs", "value": total_liabilities},
        ],
        "equity": [
            {"label": "Capital", "value": equity["equity_accounts_total"]},
            {"label": "Résultat net", "value": equity["net_result"]},
            {"label": "Total capitaux propres", "value": equity["total"]},
        ],
    }

    pl = {
        "income": [
            {"label": "Ventes / revenus", "value": equity["income_total"]},
            {"label": "Autres produits", "value": 0.0},
        ],
        "expenses": [
            {"label": "Achats / charges", "value": equity["expense_total"]},
            {"label": "Dépenses opérationnelles", "value": 0.0},
        ],
        "net_result": equity["net_result"],
    }

    cash_flow = [
        {"label": "Solde de trésorerie (Caisse + Banques)", "value": cash_and_bank},
        {"label": "Flux nets opérationnels", "value": pl["net_result"]},
        {"label": "Disponibilités nettes", "value": cash_and_bank},
    ]

    close_checklist = [
        {"label": "Mise à jour des écritures", "done": JournalEntry.query.filter_by(company_id=company_id).count() > 0},
        {"label": "Vérification des soldes bancaires", "done": BankAccount.query.filter_by(company_id=company_id).count() > 0},
        {"label": "Contrôle TVA / fiscalité", "done": any(account.account_code in {"4431", "4452"} for account in accounts)},
        {"label": "Clôture du mois en cours", "done": JournalEntry.query.filter_by(company_id=company_id).count() >= 2},
    ]

    ressources_durables = [
        {"label": "Capacité d'autofinancement (Résultat net)", "value": equity["net_result"]},
        {"label": "Augmentation de capital", "value": equity["equity_accounts_total"]},
        {"label": "Nouvelles dettes financières", "value": 0.0},
    ]
    total_ressources_durables = sum(item["value"] for item in ressources_durables)

    emplois_durables = [
        {"label": "Acquisitions d'immobilisations", "value": fixed_assets},
        {"label": "Remboursements de dettes financières", "value": 0.0},
        {"label": "Distributions de dividendes", "value": 0.0},
    ]
    total_emplois_durables = sum(item["value"] for item in emplois_durables)

    # BFR (besoin en fonds de roulement) = operating assets tied up in the
    # cycle minus operating liabilities financing it. Must include TVA
    # récupérable/à payer and any other misc liability, or the TAFIRE will
    # never reconcile with the actual cash balance for any company that has
    # outstanding VAT (i.e. almost every real company).
    variation_bfr = (receivables + other_assets) - (suppliers_liability + vat_liability + other_liabilities)
    variation_tresorerie = total_ressources_durables - total_emplois_durables - variation_bfr

    tafire = {
        "ressources_durables": ressources_durables,
        "total_ressources_durables": total_ressources_durables,
        "emplois_durables": emplois_durables,
        "total_emplois_durables": total_emplois_durables,
        "variation_bfr": variation_bfr,
        "variation_tresorerie": variation_tresorerie,
        "tresorerie_actuelle": cash_and_bank,
        "reconciles": abs(variation_tresorerie - cash_and_bank) <= 0.01,
    }

    return {
        "balance_sheet": balance_sheet,
        "pl": pl,
        "cash_flow": cash_flow,
        "close_checklist": close_checklist,
        "tafire": tafire,
    }


@app.route("/financial-statements")
@login_required
def financial_statements():
    company = current_user.company or Company.query.first()
    if not company:
        return redirect(url_for("add_company"))
    statements = get_financial_statement_data(company.id)
    balance_ok, delta = verify_balance_sheet(company.id)
    if not balance_ok:
        flash(f"Contrôle d'intégrité comptable: écart de bilan de {delta:,.0f} XOF. Vérifiez les écritures avant clôture.", "error")
    return render_template("financial_statements.html", company=company, statements=statements)


@app.route("/reports")
@login_required
def reports():
    company = current_user.company or Company.query.first()
    if not company:
        return redirect(url_for("add_company"))

    summary = get_summary_totals(company.id)
    accounts, balances = get_account_statement_balances(company.id)
    account_rows = [
        {
            "code": account.account_code,
            "name": account.account_name,
            "class": account.account_class,
            "type": account.account_type,
            "balance": balances.get(account.id, 0.0),
        }
        for account in accounts
    ]

    balance_ok, delta = verify_balance_sheet(company.id)
    if not balance_ok:
        flash(f"Contrôle d'intégrité comptable : écart de bilan de {delta:,.0f} XOF. Vérifiez les écritures avant clôture.", "error")

    return render_template("reports.html", company=company, summary=summary, account_rows=account_rows)


@app.route("/reports/export.csv")
@login_required
def export_reports_csv():
    company = current_user.company or Company.query.first()
    if not company:
        return Response('No company', status=404)

    summary = get_summary_totals(company.id)
    si = StringIO()
    writer = csv.writer(si)
    writer.writerow(['metric', 'value'])
    for key, value in [
        ('assets', summary['assets']),
        ('liabilities', summary['liabilities']),
        ('equity', summary['equity']),
        ('income', summary['income']),
        ('expenses', summary['expenses']),
        ('net_result', summary['net_result']),
        ('cash_total', summary['cash_total']),
        ('vat_due', summary['vat_due']),
        ('working_capital', summary['working_capital']),
    ]:
        writer.writerow([key, value])
    output = si.getvalue()
    return Response(output, mimetype='text/csv', headers={"Content-Disposition": f"attachment;filename=ohada_report_{company.id}.csv"})


@app.route("/period-close")
@login_required
def period_close():
    company = current_user.company or Company.query.first()
    if not company:
        return redirect(url_for("add_company"))

    return render_template("period_close.html", company=company)


@app.route("/year-end-closing")
@login_required
def year_end_closing():
    company = current_user.company or Company.query.first()
    if not company:
        return redirect(url_for("add_company"))

    return render_template("year_end_closing.html", company=company)


@app.route("/audit-trail")
@login_required
def audit_trail():
    company = current_user.company or Company.query.first()
    entries = JournalEntry.query.filter_by(company_id=company.id).order_by(JournalEntry.created_at.desc()).all() if company else []
    return render_template("audit_trail.html", company=company, entries=entries)


@app.route("/analytics")
@login_required
def analytics_dashboard():
    company = current_user.company or Company.query.first()
    if not company:
        return redirect(url_for("add_company"))

    uploads = DataUpload.query.filter_by(company_id=company.id).order_by(DataUpload.uploaded_at.desc()).all()
    selected = uploads[0] if uploads else None
    selected_id = request.args.get("dataset_id", type=int)
    if selected_id:
        selected = DataUpload.query.filter_by(id=selected_id, company_id=company.id).first() or selected

    selected_summary = {}
    if selected:
        try:
            selected_summary = json.loads(selected.summary_json or "{}")
        except Exception:
            selected_summary = {}

    ledger_analytics = get_ledger_analytics(company.id)

    return render_template(
        "analytics.html",
        company=company,
        uploads=uploads,
        selected=selected,
        selected_summary=selected_summary,
        ledger_analytics=ledger_analytics,
        openai_configured=bool(get_setting("openai_api_key")),
    )


@app.route("/analytics/upload", methods=["POST"])
@login_required
def analytics_upload():
    company = current_user.company or Company.query.first()
    if not company:
        return redirect(url_for("add_company"))

    upload_file = request.files.get("file")
    if not upload_file or not upload_file.filename:
        flash("Choisissez un fichier à importer pour démarrer l’analyse.", "error")
        return redirect(url_for("analytics_dashboard"))

    suffix = Path(upload_file.filename).suffix.lower()
    file_type = {
        ".csv": "csv",
        ".xlsx": "excel",
        ".xls": "excel",
        ".json": "json",
        ".pdf": "pdf",
    }.get(suffix)
    if file_type is None:
        flash("Type de fichier non pris en charge. Utilisez CSV, Excel, JSON ou PDF.", "error")
        return redirect(url_for("analytics_dashboard"))

    try:
        upload_file.seek(0)
        upload, analysis = _create_upload_record(company.id, upload_file, file_type)
        flash("Fichier importé et analyse générée avec succès.", "success")
        return redirect(url_for("analytics_dashboard", dataset_id=upload.id))
    except Exception as exc:
        flash(f"Le fichier n’a pas pu être traité : {exc}", "error")
        return redirect(url_for("analytics_dashboard"))


@app.route("/analytics/<int:upload_id>")
@login_required
def analytics_detail(upload_id):
    company = current_user.company or Company.query.first()
    if not company:
        return redirect(url_for("add_company"))

    upload = DataUpload.query.filter_by(id=upload_id, company_id=company.id).first()
    if not upload:
        flash("Aucune donnée trouvée pour cette analyse.", "error")
        return redirect(url_for("analytics_dashboard"))

    selected_summary = json.loads(upload.summary_json or "{}") if upload.summary_json else {}
    uploads = DataUpload.query.filter_by(company_id=company.id).order_by(DataUpload.uploaded_at.desc()).all()
    return render_template(
        "analytics.html",
        company=company,
        uploads=uploads,
        selected=upload,
        selected_summary=selected_summary,
        ledger_analytics=get_ledger_analytics(company.id),
        openai_configured=bool(get_setting("openai_api_key")),
    )


@app.route("/analytics/<int:upload_id>/ask", methods=["POST"])
@login_required
def analytics_ask(upload_id):
    company = current_user.company or Company.query.first()
    if not company:
        return redirect(url_for("add_company"))

    upload = DataUpload.query.filter_by(id=upload_id, company_id=company.id).first()
    if not upload:
        flash("Analyse introuvable.", "error")
        return redirect(url_for("analytics_dashboard"))

    question = request.form.get("question", "").strip()
    if not question:
        flash("Posez une question sur les données pour lancer l’analyse métier.", "error")
        return redirect(url_for("analytics_detail", upload_id=upload.id))

    df = None
    if upload.file_data:
        try:
            df = _dataframe_from_bytes(upload.file_data, upload.file_type)
        except Exception:
            df = None
    if df is None:
        flash("Le fichier n’a pas pu être relu pour répondre à la question.", "error")
        return redirect(url_for("analytics_detail", upload_id=upload.id))

    analysis = json.loads(upload.summary_json or "{}")
    api_key = get_setting("openai_api_key")
    model = get_setting("openai_model", "gpt-4o-mini")
    answer = _answer_question(question, analysis.get("analysis", {}), df, api_key=api_key, model=model)
    prefix = "Réponse IA — " if answer.get("source") == "ia" else ""
    flash(prefix + answer["answer"], "success")
    return redirect(url_for("analytics_detail", upload_id=upload.id))


@app.route("/analytics/<int:upload_id>/export")
@login_required
def analytics_export(upload_id):
    company = current_user.company or Company.query.first()
    if not company:
        return redirect(url_for("add_company"))

    upload = DataUpload.query.filter_by(id=upload_id, company_id=company.id).first()
    if not upload:
        return Response("Dataset not found", status=404)

    payload = json.loads(upload.summary_json or "{}")
    output = json.dumps(payload, indent=2, ensure_ascii=False)
    return Response(output, mimetype="application/json", headers={"Content-Disposition": f"attachment; filename={upload.original_name}.analytics.json"})


@app.errorhandler(404)
def page_not_found(error):
    return render_template("404.html"), 404


@app.context_processor
def inject_company():
    company = current_user.company if hasattr(current_user, "is_authenticated") and current_user.is_authenticated else None
    user_companies = get_user_companies(current_user) if hasattr(current_user, "is_authenticated") and current_user.is_authenticated else []
    return {"active_company": company, "user_companies": user_companies}


@app.context_processor
def inject_whatsapp():
    raw_number = get_setting("whatsapp_number", "")
    digits_only = "".join(ch for ch in raw_number if ch.isdigit())
    return {"whatsapp_number": digits_only, "whatsapp_display": raw_number}


@app.context_processor
def inject_page_help():
    return {"page_help": PAGE_HELP_CONTENT.get(request.endpoint)}


# Connecteur pour Claude et ChatGPT : adresse /mcp, page /admin/mcp.
import mcp_site  # noqa: E402

mcp_site.setup(globals())


if __name__ == "__main__":
    app.run(debug=True, host="0.0.0.0", port=int(os.getenv("PORT", "9000")))
