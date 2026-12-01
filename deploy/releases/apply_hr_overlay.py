"""Add HR entry points to the pinned production shell, retaining live Meta routing.

The cloud build verifies the original file hashes before this overlay runs.
This avoids replacing production-only fixes with an older whole-file checkout.
"""
from pathlib import Path


def replace_once(source, old, new):
    if source.count(old)!=1:
        raise RuntimeError('HR overlay anchor differs from the reviewed production shell')
    return source.replace(old,new,1)


def apply(root):
    root=Path(root)
    app=root/'app.py'
    source=app.read_text(encoding='utf-8')
    source=replace_once(source,'    app.register_blueprint(smart_counselling_bp)\n',
        '    app.register_blueprint(smart_counselling_bp)\n    from modules.hr import hr_bp\n    app.register_blueprint(hr_bp)\n')
    source=replace_once(source,'            request.endpoint.startswith("accuracy.")\n',
        '            request.endpoint.startswith("accuracy.")\n            or request.endpoint.startswith("hr.")\n')
    app.write_text(source,encoding='utf-8')
    sidebar=root/'templates/includes/sidebar_master.html'
    source=sidebar.read_text(encoding='utf-8')
    link='''  {% if config.get('HR_ENABLED', false) and session.get('user_id') %}
  <a class="nav-link erp-primary-link {{ 'active' if ep.startswith('hr.') else '' }}" href="{{ url_for('hr.index') }}">
    <span class="erp-nav-mark"><i class="bi bi-person-badge-fill"></i></span>
    <span class="nav-text">Staff HR &amp; Salary Slips</span>
  </a>
  {% endif %}

'''
    source=replace_once(source,'  <!-- Leads Section -->\n','  <!-- Leads Section -->\n'+link)
    sidebar.write_text(source,encoding='utf-8')


if __name__=='__main__':
    apply('/app')
