"""Outils MCP d'OHADA360 : entreprises, utilisateurs, formules, messages de contact, newsletters."""
import json, re
from datetime import datetime, timedelta

from flask import url_for
from sqlalchemy import func, or_

from mcp_core import B, I, LIM, N, OFF, S, iso, need, num, page, register, safe_html, tool

MAIL = re.compile(r'[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+')
SAFE = ['whatsapp_number', 'contact_notify_email']


def setup(g):
    """g : globals() de app.py."""
    db, User, Company, Link, Plan, Msg, Sub, News, Sent, Run = (g[k] for k in (
        'db', 'User', 'Company', 'UserCompany', 'MembershipPlan', 'ContactMessage', 'NewsletterSubscriber', 'Newsletter', 'NewsletterDelivery', 'CronJobRun'))
    count = lambda m, **k: m.query.filter_by(**k).count()

    def one(M, i, what):
        x = db.session.get(M, num({'i': i}, 'i', 0, 0, 2 ** 31 - 1))
        if not x:
            raise ValueError(f'{what} introuvable.')
        return x

    def mail(v):
        v = need(v, 'L’adresse e-mail').lower()
        if not MAIL.fullmatch(v):
            raise ValueError('Adresse e-mail invalide.')
        return v
    plan_name = lambda i: (lambda p: (p.display_name or p.name) if p else None)(db.session.get(Plan, i) if i else None)
    urow = lambda u: {'id': u.id, 'name': u.name, 'email': u.email, 'role': u.role, 'platform_admin': bool(u.is_platform_admin), 'plan': plan_name(u.membership_plan_id), 'country': u.country, 'company_id': u.company_id, 'created': iso(u.created_at)}
    crow = lambda c: {'id': c.id, 'name': c.name, 'country': c.country, 'currency': c.currency, 'tax_id': c.tax_id, 'address': c.address, 'standard': c.ohada_version, 'created': iso(c.created_at)}
    prow = lambda p: {'id': p.id, 'name': p.name, 'display_name': p.display_name, 'price_monthly': p.price_monthly, 'price_yearly': p.price_yearly, 'max_companies': p.max_companies, 'modules': json.loads(p.modules_json or '[]'), 'default': bool(p.is_default), 'payment_link': p.payment_link, 'users': count(User, membership_plan_id=p.id)}
    nrow = lambda n: {'id': n.id, 'subject': n.subject, 'status': n.status, 'scheduled_at': iso(n.scheduled_at), 'sent_at': iso(n.sent_at), 'sent': count(Sent, newsletter_id=n.id, status='sent'), 'failed': count(Sent, newsletter_id=n.id, status='failed'), 'error': n.error_message, 'created': iso(n.created_at)}

    def auto():
        r = Run.query.filter_by(job_name='newsletters').order_by(Run.id.desc()).first()
        return bool(r and r.started_at > datetime.utcnow() - timedelta(days=2))

    @tool('site_status', 'État d’OHADA360 : comptes, entreprises, messages, newsletters, envoi des e-mails.')
    def _(h, a):
        week = datetime.utcnow() - timedelta(days=7)
        return {'users': User.query.count(), 'users_last_7_days': User.query.filter(User.created_at >= week).count(), 'companies': Company.query.count(), 'messages': Msg.query.count(), 'messages_last_7_days': Msg.query.filter(Msg.created_at >= week).count(),
                'subscribers': count(Sub, status='subscribed'), 'newsletters_scheduled': count(News, status='scheduled'), 'email': 'serveur' if g['uses_server_mail']() else 'smtp', 'sender': g['mail_sender'](), 'scheduled_sending_active': auto()}

    @tool('list_companies', 'Entreprises inscrites.', search=S('Nom'), limit=LIM, offset=OFF)
    def _(h, a):
        q = Company.query.order_by(Company.id.desc())
        if a.get('search'):
            q = q.filter(Company.name.contains(str(a['search']), autoescape=True))
        t, rows = page(q, a)
        return {**t, 'companies': [{**crow(c), 'members': count(Link, company_id=c.id, is_active=True)} for c in rows]}

    @tool('get_company', 'Une entreprise : membres et volume d’activité (sans le détail comptable).', False, ['id'], id=I())
    def _(h, a):
        c = one(Company, a['id'], 'Entreprise')
        names = {'customers': 'Customer', 'suppliers': 'Supplier', 'invoices': 'Invoice', 'journal_entries': 'JournalEntry', 'bank_accounts': 'BankAccount', 'files': 'DataUpload'}
        return {**crow(c), 'counts': {k: count(g[m], company_id=c.id) for k, m in names.items()},
                'members': [{**urow(u), 'role_here': l.role, 'active': bool(l.is_active)} for l, u in db.session.query(Link, User).join(User, User.id == Link.user_id).filter(Link.company_id == c.id).limit(100)]}

    @tool('update_company', 'Corrige la fiche d’une entreprise.', True, ['id'], id=I(), name=S(), tax_id=S(), address=S())
    def _(h, a):
        c = one(Company, a['id'], 'Entreprise')
        for k, n in (('name', 180), ('tax_id', 80), ('address', 255)):
            if k in a:
                setattr(c, k, (need(a[k], 'Le nom') if k == 'name' else str(a[k]).strip())[:n])
        db.session.commit()
        return crow(c)

    @tool('list_users', 'Utilisateurs et leur formule.', search=S('Nom ou e-mail'), plan=S('Nom de la formule'), limit=LIM, offset=OFF)
    def _(h, a):
        q = User.query.order_by(User.id.desc())
        if a.get('search'):
            q = q.filter(or_(User.name.contains(str(a['search']), autoescape=True), User.email.contains(str(a['search']), autoescape=True)))
        if a.get('plan'):
            q = q.filter(User.membership_plan_id.in_([p.id for p in Plan.query.filter(or_(Plan.name == a['plan'], Plan.display_name == a['plan']))]))
        t, rows = page(q, a)
        return {**t, 'users': [urow(u) for u in rows]}

    @tool('get_user', 'Un utilisateur et ses entreprises.', False, ['id'], id=I())
    def _(h, a):
        u = one(User, a['id'], 'Utilisateur')
        return {**urow(u), 'companies': [{'id': c.id, 'name': c.name, 'role': l.role, 'active': bool(l.is_active)} for l, c in db.session.query(Link, Company).join(Company, Company.id == Link.company_id).filter(Link.user_id == u.id)]}

    @tool('set_user_plan', 'Change la formule d’un utilisateur, par exemple après un paiement vérifié.', True, ['user_id', 'plan'], user_id=I(), plan=S('Nom de la formule : voir list_plans'))
    def _(h, a):
        u = one(User, a['user_id'], 'Utilisateur')
        p = Plan.query.filter(or_(Plan.name == a['plan'], Plan.display_name == a['plan'])).first()
        if not p:
            raise ValueError('Formule inconnue. Voir list_plans.')
        u.membership_plan_id = p.id
        db.session.commit()
        return urow(u)

    @tool('send_password_link', 'Envoie à un utilisateur le lien pour choisir un nouveau mot de passe.', True, ['user_id'], user_id=I())
    def _(h, a):
        u = one(User, a['user_id'], 'Utilisateur')
        return {'sent': bool(g['send_reset'](u)), 'to': u.email}

    @tool('list_plans', 'Formules, prix et modules.')
    def _(h, a):
        return [prow(p) for p in Plan.query.order_by(Plan.price_monthly)]

    @tool('update_plan', 'Change le prix ou le contenu d’une formule. Les prix sont publics dès l’enregistrement.', True, ['id'], id=I(), display_name=S(), price_monthly=N('En FCFA', minimum=0), price_yearly=N('En FCFA', minimum=0), max_companies=I(minimum=1), payment_link=S('Adresse https, ou vide'),
          modules={'type': 'array', 'items': {'type': 'string'}, 'description': 'Liste complète des modules, qui remplace l’ancienne'})
    def _(h, a):
        p = one(Plan, a['id'], 'Formule')
        for k in ('price_monthly', 'price_yearly'):
            if k in a:
                v = float(a[k])
                if not 0 <= v < 1e9:
                    raise ValueError('Prix invalide.')
                setattr(p, k, v)
        if 'max_companies' in a:
            p.max_companies = max(1, int(a['max_companies']))
        if 'display_name' in a:
            p.display_name = need(a['display_name'], 'Le nom')[:80]
        if 'payment_link' in a:
            v = str(a['payment_link']).strip()
            if v and not v.startswith('https://'):
                raise ValueError('Le lien de paiement doit commencer par https://.')
            p.payment_link = v[:500]
        if 'modules' in a:
            known = sorted({m for x in Plan.query for m in json.loads(x.modules_json or '[]')})
            if not isinstance(a['modules'], list) or not a['modules'] or set(a['modules']) - set(known):
                raise ValueError('Modules possibles : ' + ', '.join(known))
            p.modules_json = json.dumps(a['modules'])
        db.session.commit()
        return prow(p)

    @tool('list_messages', 'Messages reçus par le formulaire de contact.', search=S('Nom, e-mail ou texte'), limit=LIM, offset=OFF)
    def _(h, a):
        q = Msg.query.order_by(Msg.id.desc())
        if a.get('search'):
            q = q.filter(or_(*(c.contains(str(a['search']), autoescape=True) for c in (Msg.name, Msg.email, Msg.message))))
        t, rows = page(q, a)
        return {**t, 'messages': [{'id': m.id, 'name': m.name, 'email': m.email, 'company': m.company_name, 'message': m.message[:300], 'cut': len(m.message) > 300, 'date': iso(m.created_at)} for m in rows]}

    @tool('get_message', 'Texte complet d’un message.', False, ['id'], id=I())
    def _(h, a):
        m = one(Msg, a['id'], 'Message')
        return {'id': m.id, 'name': m.name, 'email': m.email, 'company': m.company_name, 'message': m.message, 'date': iso(m.created_at)}

    @tool('reply_message', 'Répond par e-mail à un message de contact.', True, ['id', 'text'], id=I(), text=S('Texte simple'), subject=S())
    def _(h, a):
        m = one(Msg, a['id'], 'Message')
        ok, err = g['send_email_multipart'](mail(m.email), re.sub(r'\s+', ' ', str(a.get('subject') or 'Votre message à OHADA360'))[:200], need(a['text'], 'La réponse'))
        if not ok:
            raise ValueError('E-mail non envoyé : ' + str(err)[:200])
        return {'sent': True, 'to': m.email}

    @tool('delete_message', 'Supprime définitivement un message, par exemple un message indésirable.', True, ['id'], True, id=I())
    def _(h, a):
        m = one(Msg, a['id'], 'Message')
        db.session.delete(m)
        db.session.commit()
        return {'deleted': a['id']}

    @tool('list_subscribers', 'Abonnés à la newsletter.', status=S(enum=['subscribed', 'unsubscribed']), limit=LIM, offset=OFF)
    def _(h, a):
        q = Sub.query.order_by(Sub.id.desc())
        if a.get('status'):
            q = q.filter_by(status=a['status'])
        t, rows = page(q, a)
        return {**t, 'subscribers': [{'id': s.id, 'email': s.email, 'status': s.status, 'source': s.source, 'since': iso(s.subscribed_at)} for s in rows]}

    @tool('add_subscriber', 'Ajoute un abonné qui a donné son accord. Une personne désabonnée n’est pas réinscrite.', True, ['email'], email=S())
    def _(h, a):
        e = mail(a['email'])
        s = Sub.query.filter_by(email=e).first()
        if s and s.status != 'subscribed':
            raise ValueError('Cette personne s’est désabonnée : elle doit se réinscrire elle-même.')
        if not s:
            s = Sub(email=e, source='admin', status='subscribed', unsubscribe_token=g['generate_unsubscribe_token']())
            db.session.add(s)
            db.session.commit()
        return {'id': s.id, 'email': s.email, 'status': s.status}

    @tool('unsubscribe', 'Désabonne une adresse de la newsletter.', True, ['email'], email=S())
    def _(h, a):
        s = Sub.query.filter_by(email=mail(a['email'])).first()
        if not s:
            raise ValueError('Abonné introuvable.')
        s.status, s.unsubscribed_at = 'unsubscribed', datetime.utcnow()
        db.session.commit()
        return {'email': s.email, 'status': s.status}

    @tool('list_newsletters', 'Newsletters : brouillons, programmées, envoyées.', status=S(enum=['draft', 'scheduled', 'sending', 'sent', 'failed']), limit=LIM, offset=OFF)
    def _(h, a):
        q = News.query.order_by(News.id.desc())
        if a.get('status'):
            q = q.filter_by(status=a['status'])
        t, rows = page(q, a)
        return {**t, 'newsletters': [nrow(n) for n in rows]}

    @tool('get_newsletter', 'Contenu d’une newsletter.', False, ['id'], id=I())
    def _(h, a):
        n = one(News, a['id'], 'Newsletter')
        return {**nrow(n), 'html': n.content}

    def editable(i):
        n = one(News, i, 'Newsletter')
        if n.status not in ('draft', 'scheduled'):
            raise ValueError('Cette newsletter est déjà partie.')
        return n

    @tool('save_newsletter', 'Crée un brouillon, ou modifie une newsletter pas encore envoyée si id est donné.', True, ['subject', 'html'], id=I(), subject=S(), html=S('HTML simple'))
    def _(h, a):
        n = editable(a['id']) if a.get('id') else News(status='draft', created_by=h.user.id)
        n.subject, n.content = re.sub(r'\s+', ' ', need(a['subject'], 'Le sujet'))[:255], safe_html(need(a['html'], 'Le contenu'))
        db.session.add(n)
        db.session.commit()
        return nrow(n)

    @tool('test_newsletter', 'Envoie une newsletter à une seule adresse, pour vérifier.', True, ['id', 'email'], id=I(), email=S())
    def _(h, a):
        n, link = one(News, a['id'], 'Newsletter'), url_for('newsletter_unsubscribe', token='apercu', _external=True)
        ok, err = g['send_email_multipart'](mail(a['email']), '[TEST] ' + n.subject, g['build_newsletter_text'](n.content, link), g['build_newsletter_html'](n.subject, n.content, link))
        if not ok:
            raise ValueError('E-mail non envoyé : ' + str(err)[:200])
        return {'sent': True, 'to': a['email']}

    @tool('schedule_newsletter', 'Programme une newsletter.', True, ['id', 'at'], id=I(), at=S('Date et heure UTC, ex. 2027-01-15T09:00'))
    def _(h, a):
        n = editable(a['id'])
        try:
            when = datetime.strptime(str(a['at']).rstrip('Z')[:16], '%Y-%m-%dT%H:%M')
        except ValueError:
            raise ValueError('Date attendue : 2027-01-15T09:00 (heure UTC).')
        if when < datetime.utcnow():
            raise ValueError('Cette date est passée.')
        n.scheduled_at, n.timezone, n.status, n.error_message = when, 'UTC', 'scheduled', ''
        db.session.commit()
        return {**nrow(n), **({} if auto() else {'warning': 'La tâche planifiée du serveur ne tourne pas : rien ne partira tout seul tant qu’elle n’est pas activée.'})}

    @tool('cancel_newsletter', 'Annule une programmation. La newsletter redevient un brouillon.', True, ['id'], id=I())
    def _(h, a):
        n = editable(a['id'])
        n.status, n.scheduled_at = 'draft', None
        db.session.commit()
        return nrow(n)

    @tool('send_newsletter', 'Envoie maintenant une newsletter à tous les abonnés. Irréversible.', True, ['id', 'expected_recipients'], True, id=I(), expected_recipients=I('Nombre d’abonnés annoncé au propriétaire : voir site_status'))
    def _(h, a):
        n, total = editable(a['id']), count(Sub, status='subscribed')
        if not total or a['expected_recipients'] != total:
            raise ValueError(f'Il y a {total} abonné(s). Annoncez ce nombre au propriétaire avant l’envoi.')
        late = News.query.filter(News.status == 'scheduled', News.scheduled_at <= datetime.utcnow(), News.id != n.id).count()
        if late:
            raise ValueError(f'{late} autre(s) newsletter(s) en retard partirai(en)t aussi. Annulez-les d’abord avec cancel_newsletter.')
        n.scheduled_at, n.timezone, n.status = datetime.utcnow(), 'UTC', 'scheduled'
        db.session.commit()
        g['process_scheduled_newsletters']()
        db.session.refresh(n)
        return nrow(n)

    @tool('delete_newsletter', 'Supprime un brouillon.', True, ['id'], True, id=I())
    def _(h, a):
        n = editable(a['id'])
        db.session.delete(n)
        db.session.commit()
        return {'deleted': a['id']}

    @tool('get_settings', 'Réglages modifiables ici. Les clés et mots de passe ne sont jamais montrés.')
    def _(h, a):
        return {k: g['get_setting'](k, '') for k in SAFE}

    @tool('update_setting', 'Change le numéro WhatsApp affiché ou l’adresse qui reçoit les messages de contact.', True, ['key', 'value'], key=S(enum=SAFE), value=S())
    def _(h, a):
        if a['key'] not in SAFE:
            raise ValueError('Réglage non modifiable ici.')
        v = str(a['value']).strip()
        if a['key'] == 'whatsapp_number' and not re.fullmatch(r'\+?\d{8,15}', v):
            raise ValueError('Numéro attendu au format +447846894377.')
        g['set_setting'](a['key'], mail(v) if a['key'] == 'contact_notify_email' else v)
        db.session.commit()
        return {a['key']: v}

    register(g['app'], db, User, g['current_user'], lambda u: bool(u.is_platform_admin), 'https://ohada360.com', 'OHADA360',
             'Administration d’OHADA360 (comptabilité SYSCOHADA) : entreprises, utilisateurs, formules, messages de contact et newsletters.',
             'les entreprises, les utilisateurs, les formules, les messages et les newsletters', 'répondre aux messages, changer les formules, envoyer les newsletters', '/admin/settings')
