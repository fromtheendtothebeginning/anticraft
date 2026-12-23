import { useState, useEffect } from 'react'
import { Link } from 'react-router-dom'
import Navbar from '../components/Navbar'
import { renderMd, sanitizeUrl } from '../utils/markdown'
import ProjectCover from '../components/ProjectCover'
import Reveal from '../components/Reveal'
import { ContactIcon } from '../components/Icons'
import { t } from '../i18n'

const icpNumber = import.meta.env.VITE_ICP_NUMBER?.trim()

export default function HomePage() {
  const [mounted, setMounted] = useState(false)
  const [recentProjects, setRecentProjects] = useState([])
  const [projectsLoading, setProjectsLoading] = useState(true)
  const [friendLinks, setFriendLinks] = useState([])
  const [contactSettings, setContactSettings] = useState({
    contact_items: [
      { label: '邮箱', value: 'jianghuxingxzhe@icloud.com', type: 'link', icon: 'email' },
      { label: 'GitHub', value: 'https://github.com/fromtheendtothebeginning', type: 'link', icon: 'github' },
    ],
  })

  useEffect(() => {
    setMounted(true)
  }, [])

  useEffect(() => {
    fetch('/api/projects')
      .then(r => r.json())
      .then(d => setRecentProjects((d.projects || []).slice(0, 3)))
      .catch(() => {})
      .finally(() => setProjectsLoading(false))
  }, [])

  useEffect(() => {
    fetch('/api/friend-links')
      .then(r => r.json())
      .then(d => setFriendLinks(d.links || []))
      .catch(() => {})
  }, [])

  useEffect(() => {
    fetch('/api/site-settings')
      .then(r => r.json())
      .then(d => d && setContactSettings({ ...contactSettings, ...d }))
      .catch(() => {})
  }, [])

  // 从其他页面带 hash 跳转（如 /#projects）时滚动到对应模块
  useEffect(() => {
    if (window.location.hash) {
      const id = window.location.hash.slice(1)
      const el = document.getElementById(id)
      if (el) {
        setTimeout(() => el.scrollIntoView({ behavior: 'smooth' }), 100)
      }
    }
  }, [mounted])

  return (
    <div className={`app ${mounted ? 'mounted' : ''}`}>
      <div className="bg-grid" />
      <div className="bg-glow glow-1" />
      <div className="bg-glow glow-2" />
      <div className="bg-glow glow-3" />

      {/* 导航 */}
      <Navbar activePage="home" />

      <section className="hero">
        <div className="hero-content">
          <div className="hero-badge">
            <span className="badge-dot" />
            EST. 2026
          </div>
          <h1 className="hero-title">
            <span className="title-en">anticraft</span>
            <span className="title-divider">·</span>
            <span className="title-cn">逆匠</span>
          </h1>
          <div className="hero-actions">
            <a href="#projects" className="btn btn-primary">
              {t('home.hero.explore')}
              <span className="btn-arrow">→</span>
            </a>
          </div>
        </div>
        <div className="hero-scroll">
          <div className="scroll-line" />
          <span className="scroll-text">{t('home.hero.scroll')}</span>
        </div>
      </section>

      <section id="projects" className="section projects-section">
        <div className="section-inner">
          <Reveal className="section-header">
            <span className="section-tag">PROJECTS</span>
            <h2 className="section-title">{t('home.projects.title')}</h2>
            <p className="section-desc">{t('home.projects.desc')}</p>
          </Reveal>
          <div className="project-grid">
            {projectsLoading ? (
              <Reveal className="project-card">
                <div className="project-card-bg" />
                <div className="project-card-content">
                  <p>{t('home.projects.loading')}</p>
                </div>
              </Reveal>
            ) : recentProjects.length === 0 ? (
              <Reveal className="project-card">
                <div className="project-card-bg" />
                <div className="project-card-content">
                  <h3>{t('home.projects.emptyTitle')}</h3>
                  <p>{t('home.projects.emptyDesc')}</p>
                </div>
              </Reveal>
            ) : (
              recentProjects.map(p => (
                <Reveal as={Link} to={`/projects/${p.id}`} key={p.id} className="project-card">
                  {p.cover_url ? (
                    <ProjectCover src={p.cover_url} alt={p.name} className="project-cover" bgColor={p.bg_color} />
                  ) : (
                    <div className="project-card-bg" />
                  )}
                  <div className="project-card-content">
                    {p.tags && p.tags.length > 0 && (
                      <div className="project-tags">
                        {p.tags.map(t => <span key={t} className="tag">{t}</span>)}
                      </div>
                    )}
                    <h3>{p.name}</h3>
                    <div
                      className="markdown-body project-card-desc"
                      dangerouslySetInnerHTML={{ __html: renderMd(p.description || '') }}
                    />
                  </div>
                </Reveal>
              ))
            )}
          </div>
        </div>
      </section>

      {friendLinks.length > 0 && (
        <section id="friends" className="section friends-section">
          <div className="section-inner">
            <Reveal className="section-header">
              <span className="section-tag">LINKS</span>
              <h2 className="section-title">{t('home.friends.title')}</h2>
              <p className="section-desc">{t('home.friends.desc')}</p>
            </Reveal>
            <Reveal className="friend-links-grid">
              {friendLinks.filter(f => sanitizeUrl(f.url)).map(f => (
                <a key={f.id} href={f.url} target="_blank" rel="noopener noreferrer" className="friend-link-card">
                  <span className="friend-link-name">{f.name}</span>
                  {f.description && <span className="friend-link-desc">{f.description}</span>}
                </a>
              ))}
            </Reveal>
          </div>
        </section>
      )}

      <section id="contact" className="section contact-section">
        <div className="section-inner">
          <Reveal className="section-header">
            <span className="section-tag">CONTACT</span>
            <h2 className="section-title">{t('home.contact.title')}</h2>
            <p className="section-desc">{t('home.contact.desc')}</p>
          </Reveal>
          <Reveal className="contact-links">
            {(contactSettings.contact_items || []).map((item, i) => {
              const isMail = /^mailto:/i.test(item.value) || /@/.test(item.value) && !/^https?:/i.test(item.value)
              const iconEl = <span className="contact-icon"><ContactIcon icon={item.icon} type={item.type} /></span>
              const inner = (
                <>
                  {iconEl}
                  <div>
                    <span className="contact-label">{item.label}</span>
                    {item.description && <span className="contact-desc">{item.description}</span>}
                  </div>
                </>
              )
              const asLink = item.type === 'link' && (isMail || sanitizeUrl(item.value) !== null)
              return asLink ? (
                <a
                  key={i}
                  href={isMail ? `mailto:${item.value.replace(/^mailto:/i, '')}` : item.value}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="contact-item"
                >
                  {inner}
                </a>
              ) : (
                <div key={i} className="contact-item contact-item-text">{inner}</div>
              )
            })}
          </Reveal>
        </div>
      </section>

      <footer className="footer">
        <div className="footer-inner">
          <p className="footer-copyright">
            © {new Date().getFullYear()} <strong>anticraft</strong> · 逆匠
          </p>
          {icpNumber && (
            <a
              className="footer-icp"
              href="https://beian.miit.gov.cn/"
              target="_blank"
              rel="noopener noreferrer"
            >
              {icpNumber}
            </a>
          )}
          <p className="footer-motto">{t('home.footer.motto')}</p>
        </div>
      </footer>
    </div>
  )
}
