const API_BASE = '/api';

// ── DOM Elements ──────────────────────────────────────────────────────────
const loginView = document.getElementById('login-view');
const dashboardView = document.getElementById('dashboard-view');
const loginForm = document.getElementById('login-form');
const loginError = document.getElementById('login-error');
const loginSubmitBtn = document.getElementById('login-submit-btn');
const togglePasswordBtn = document.getElementById('toggle-password');
const logoutBtn = document.getElementById('logout-btn');
const manualRefreshBtn = document.getElementById('manual-refresh-btn');

const sidebar = document.getElementById('sidebar');
const sidebarOverlay = document.getElementById('sidebar-overlay');
const mobileMenuBtn = document.getElementById('mobile-menu-btn');

const sections = document.querySelectorAll('.content-section');
const navLinks = document.querySelectorAll('.nav-links a');
const hospitalSelector = document.getElementById('hospital-selector');
const pageTitle = document.getElementById('page-title');
const pageSubtitle = document.getElementById('page-subtitle');
const lastSyncedEl = document.getElementById('last-synced-time');

// Appointments filters
const apptSearchInput = document.getElementById('appointment-search');
const statusPills = document.querySelectorAll('#status-filter-pills .pill-tab');

// Slots filters
const filterDoctorEl = document.getElementById('filter-doctor');
const filterSlotDateEl = document.getElementById('filter-slot-date');
const filterSlotStatusEl = document.getElementById('filter-slot-status');

// Directory search
const doctorSearchInput = document.getElementById('doctor-search');

// State
let authHeader = '';
let selectedHospitalId = '';
let selectedStatusFilter = '';
let allAppointmentsCache = [];
let allSlotsCache = [];
let allDoctorsCache = [];
let allHospitalsCache = [];

const SECTION_META = {
    'appointments-section': {
        title: 'Appointments Overview',
        sub: 'Real-time multi-hospital booking feed & voice agent telemetry',
    },
    'slots-section': {
        title: 'Manage Doctor Slots',
        sub: 'Create open appointment slots and monitor rolling 14-day capacity',
    },
    'directory-section': {
        title: 'Doctors & Hospitals',
        sub: 'Partner clinics, specialties, and active medical roster',
    },
    'notifications-section': {
        title: 'WhatsApp & SMS Confirmations',
        sub: 'Preview and test multilingual receipts via Green-API & Twilio',
    },
};

// ── Helpers ───────────────────────────────────────────────────────────────
function escapeHtml(value) {
    return String(value ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

function getInitials(name) {
    const parts = String(name || '?').trim().split(/\s+/);
    if (parts.length >= 2) return (parts[0][0] + parts[1][0]).toUpperCase();
    return parts[0].slice(0, 2).toUpperCase();
}

function hospitalTagClass(name) {
    const lo = String(name || '').toLowerCase();
    if (lo.includes('apollo')) return 'hosp-tag hosp-apollo';
    if (lo.includes('manipal')) return 'hosp-tag hosp-manipal';
    if (lo.includes('fortis')) return 'hosp-tag hosp-fortis';
    return 'hosp-tag';
}

function showToast(message, type = 'info') {
    const container = document.getElementById('toast-container');
    const toast = document.createElement('div');
    toast.className = `toast toast-${type}`;
    toast.textContent = message;
    container.appendChild(toast);
    setTimeout(() => {
        toast.style.opacity = '0';
        toast.style.transform = 'translateY(8px)';
        toast.style.transition = 'all 0.2s ease';
        setTimeout(() => toast.remove(), 220);
    }, 3200);
}

function updateSyncClock() {
    if (!lastSyncedEl) return;
    const now = new Date();
    lastSyncedEl.textContent = `Updated ${now.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })}`;
}

function withHospitalQuery(endpoint) {
    if (!selectedHospitalId) return endpoint;
    const sep = endpoint.includes('?') ? '&' : '?';
    return `${endpoint}${sep}hospital_id=${encodeURIComponent(selectedHospitalId)}`;
}

function activeSectionId() {
    return document.querySelector('.nav-links a.active')?.getAttribute('data-target') || 'appointments-section';
}

// Default dates for slot creation & notification preview
function setDefaultDates() {
    const tomorrow = new Date(Date.now() + 86400000).toISOString().slice(0, 10);
    const slotDate = document.getElementById('slot-date');
    const notifyDate = document.getElementById('notify-date');
    if (slotDate && !slotDate.value) slotDate.value = tomorrow;
    if (notifyDate && !notifyDate.value) notifyDate.value = tomorrow;
}

// ── Mobile Drawer ─────────────────────────────────────────────────────────
function closeSidebar() {
    sidebar?.classList.remove('open');
    sidebarOverlay?.classList.add('hidden');
}

mobileMenuBtn?.addEventListener('click', () => {
    sidebar.classList.add('open');
    sidebarOverlay.classList.remove('hidden');
});

sidebarOverlay?.addEventListener('click', closeSidebar);

// ── Password Visibility Toggle ────────────────────────────────────────────
togglePasswordBtn?.addEventListener('click', () => {
    const pw = document.getElementById('password');
    pw.type = pw.type === 'password' ? 'text' : 'password';
});

// ── Authentication ────────────────────────────────────────────────────────
const savedAuth = sessionStorage.getItem('voxmed_auth');
if (savedAuth) {
    authHeader = savedAuth;
    showDashboard();
}

loginForm.addEventListener('submit', async (e) => {
    e.preventDefault();
    const user = document.getElementById('username').value.trim();
    const pass = document.getElementById('password').value;

    loginError.classList.add('hidden');
    loginSubmitBtn.disabled = true;
    loginSubmitBtn.querySelector('span').textContent = 'Signing in…';

    const header = `Basic ${btoa(`${user}:${pass}`)}`;
    try {
        const res = await fetch(`${API_BASE}/dashboard-stats`, {
            headers: { Authorization: header },
        });
        if (res.ok) {
            authHeader = header;
            sessionStorage.setItem('voxmed_auth', authHeader);
            showDashboard();
            showToast('Welcome back to VoxMed AI Console', 'success');
        } else {
            loginError.textContent = 'Invalid username or password.';
            loginError.classList.remove('hidden');
        }
    } catch {
        loginError.textContent = 'Network error. Please verify the backend server is reachable.';
        loginError.classList.remove('hidden');
    } finally {
        loginSubmitBtn.disabled = false;
        loginSubmitBtn.querySelector('span').textContent = 'Sign In to Dashboard';
    }
});

logoutBtn.addEventListener('click', () => {
    sessionStorage.removeItem('voxmed_auth');
    authHeader = '';
    closeSidebar();
    dashboardView.classList.add('hidden');
    loginView.classList.remove('hidden');
    loginForm.reset();
});

function showDashboard() {
    loginView.classList.add('hidden');
    dashboardView.classList.remove('hidden');
    setDefaultDates();
    updateWhatsAppPreview();
    loadHospitals();
    loadDashboardData();
}

// ── Navigation ────────────────────────────────────────────────────────────
function switchSection(targetId) {
    navLinks.forEach((l) => {
        l.classList.toggle('active', l.getAttribute('data-target') === targetId);
    });
    sections.forEach((sec) => {
        sec.classList.toggle('hidden', sec.id !== targetId);
    });

    const meta = SECTION_META[targetId];
    if (meta) {
        pageTitle.textContent = meta.title;
        pageSubtitle.textContent = meta.sub;
    }

    closeSidebar();

    if (targetId === 'appointments-section') loadDashboardData();
    if (targetId === 'slots-section') loadSlotsAndDoctors();
    if (targetId === 'directory-section') loadDirectory();
    if (targetId === 'notifications-section') updateWhatsAppPreview();
}

navLinks.forEach((link) => {
    link.addEventListener('click', (e) => {
        e.preventDefault();
        switchSection(link.getAttribute('data-target'));
    });
});

// ── Hospital Selector & Manual Refresh ────────────────────────────────────
hospitalSelector?.addEventListener('change', (e) => {
    selectedHospitalId = e.target.value;
    const sec = activeSectionId();
    loadDashboardData();
    if (sec === 'slots-section') loadSlotsAndDoctors();
    if (sec === 'directory-section') loadDirectory();
});

manualRefreshBtn?.addEventListener('click', async () => {
    manualRefreshBtn.disabled = true;
    try {
        await loadDashboardData();
        const sec = activeSectionId();
        if (sec === 'slots-section') await loadSlotsAndDoctors();
        if (sec === 'directory-section') await loadDirectory();
        showToast('Dashboard synced with live database', 'info');
    } finally {
        manualRefreshBtn.disabled = false;
    }
});

// ── API Wrapper ───────────────────────────────────────────────────────────
async function apiFetch(endpoint, options = {}) {
    const res = await fetch(`${API_BASE}${endpoint}`, {
        ...options,
        headers: {
            Authorization: authHeader,
            'Content-Type': 'application/json',
            ...options.headers,
        },
    });

    if (res.status === 401) {
        logoutBtn.click();
        throw new Error('Unauthorized');
    }

    if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `HTTP ${res.status}`);
    }

    return res.json();
}

// ── Hospitals Loader ──────────────────────────────────────────────────────
async function loadHospitals() {
    try {
        const hospitals = await apiFetch('/hospitals');
        allHospitalsCache = hospitals;
        if (!hospitalSelector) return;
        const currentVal = hospitalSelector.value;
        hospitalSelector.innerHTML = '<option value="">All Hospitals</option>';
        hospitals.forEach((h) => {
            const opt = document.createElement('option');
            opt.value = h.id;
            opt.textContent = h.city ? `${h.name} (${h.city})` : h.name;
            hospitalSelector.appendChild(opt);
        });
        hospitalSelector.value = currentVal;
    } catch (err) {
        console.error('loadHospitals error:', err);
    }
}

// ── Dashboard Stats & Appointments ────────────────────────────────────────
async function loadDashboardData() {
    try {
        const stats = await apiFetch(withHospitalQuery('/dashboard-stats'));
        document.getElementById('stat-today-appointments').textContent = stats.today_appointments ?? 0;
        document.getElementById('stat-total-active').textContent = stats.total_active_appointments ?? 0;
        document.getElementById('stat-total-doctors').textContent = stats.total_doctors ?? 0;
        document.getElementById('stat-total-hospitals').textContent = stats.total_hospitals ?? 0;
        const navBadge = document.getElementById('nav-badge-active');
        if (navBadge) navBadge.textContent = stats.total_active_appointments ?? 0;

        await loadAppointments();
        updateSyncClock();
    } catch (err) {
        console.error('loadDashboardData error:', err);
    }
}

async function loadAppointments() {
    try {
        allAppointmentsCache = await apiFetch(withHospitalQuery('/appointments'));
        updateStatusCounts();
        renderAppointmentsTable();
    } catch (err) {
        console.error('loadAppointments error:', err);
    }
}

function updateStatusCounts() {
    const counts = { all: allAppointmentsCache.length, BOOKED: 0, COMPLETED: 0, RESCHEDULED: 0, CANCELED: 0 };
    allAppointmentsCache.forEach((a) => {
        if (counts[a.status] !== undefined) counts[a.status]++;
    });
    Object.entries(counts).forEach(([k, v]) => {
        const el = document.getElementById(`cnt-${k}`);
        if (el) el.textContent = v;
    });
}

function renderAppointmentsTable() {
    const query = (apptSearchInput?.value || '').trim().toLowerCase();
    const filtered = allAppointmentsCache.filter((app) => {
        if (selectedStatusFilter && app.status !== selectedStatusFilter) return false;
        if (!query) return true;
        const hay = `${app.id} #vm-${app.id} ${app.patient_name} ${app.patient_phone || ''} ${app.doctor_name} ${app.hospital_name || ''} ${app.slot_date} ${app.slot_time}`.toLowerCase();
        return hay.includes(query);
    });

    const tbody = document.querySelector('#appointments-table tbody');
    const emptyEl = document.getElementById('appointments-empty');
    const countLabel = document.getElementById('appointments-count-label');

    countLabel.textContent = `Showing ${filtered.length} of ${allAppointmentsCache.length} total appointments`;
    tbody.innerHTML = '';

    if (filtered.length === 0) {
        emptyEl.classList.remove('hidden');
        return;
    }
    emptyEl.classList.add('hidden');

    filtered.forEach((app) => {
        const hospName = app.hospital_name || 'Apollo Hospital';
        const phoneDisplay = app.patient_phone ? escapeHtml(app.patient_phone) : 'No phone recorded';
        const tr = document.createElement('tr');
        tr.innerHTML = `
            <td><span class="ref-chip">#VM-${escapeHtml(app.id)}</span></td>
            <td>
                <div class="patient-cell">
                    <div class="avatar-circle">${escapeHtml(getInitials(app.patient_name))}</div>
                    <div>
                        <div class="patient-name">${escapeHtml(app.patient_name)}</div>
                        <div class="patient-phone">${phoneDisplay}</div>
                    </div>
                </div>
            </td>
            <td><span class="${hospitalTagClass(hospName)}">${escapeHtml(hospName)}</span></td>
            <td><strong>${escapeHtml(app.doctor_name)}</strong></td>
            <td>
                <div class="sched-date">${escapeHtml(app.slot_date)}</div>
                <div class="sched-time">${escapeHtml(app.slot_time)}</div>
            </td>
            <td><span class="status-badge status-${escapeHtml(app.status)}">${escapeHtml(app.status)}</span></td>
            <td class="col-right">
                ${app.status === 'BOOKED'
                    ? `<button class="btn btn-danger-soft cancel-btn" data-id="${escapeHtml(app.id)}">Cancel</button>`
                    : '<span style="color:#94a3b8;font-size:0.82rem;">—</span>'}
            </td>
        `;
        tbody.appendChild(tr);
    });
}

apptSearchInput?.addEventListener('input', renderAppointmentsTable);

statusPills.forEach((pill) => {
    pill.addEventListener('click', () => {
        statusPills.forEach((p) => p.classList.remove('active'));
        pill.classList.add('active');
        selectedStatusFilter = pill.getAttribute('data-status') || '';
        renderAppointmentsTable();
    });
});

// Two-step inline cancel via event delegation
document.querySelector('#appointments-table tbody').addEventListener('click', async (e) => {
    const btn = e.target.closest('.cancel-btn');
    if (!btn) return;

    if (!btn.dataset.confirming) {
        btn.dataset.confirming = '1';
        btn.textContent = 'Confirm Cancel?';
        btn.classList.add('btn-danger-confirm');

        const reset = () => {
            if (!btn.dataset.confirming) return;
            delete btn.dataset.confirming;
            btn.textContent = 'Cancel';
            btn.classList.remove('btn-danger-confirm');
        };
        btn._resetTimer = setTimeout(reset, 4000);
        document.addEventListener('click', function onOutside(ev) {
            if (!btn.contains(ev.target)) {
                clearTimeout(btn._resetTimer);
                reset();
                document.removeEventListener('click', onOutside);
            }
        });
        return;
    }

    clearTimeout(btn._resetTimer);
    delete btn.dataset.confirming;
    const id = btn.getAttribute('data-id');
    btn.disabled = true;
    btn.textContent = 'Cancelling…';

    try {
        await apiFetch(`/appointments/${id}`, { method: 'DELETE' });
        showToast(`Appointment #VM-${id} canceled & slot released`, 'success');
        await loadDashboardData();
    } catch (err) {
        showToast(`Cancel failed: ${err.message}`, 'error');
        btn.disabled = false;
        btn.textContent = 'Cancel';
        btn.classList.remove('btn-danger-confirm');
    }
});

// ── Slots Management ──────────────────────────────────────────────────────
async function loadSlotsAndDoctors() {
    try {
        const [doctors, slots] = await Promise.all([
            apiFetch(withHospitalQuery('/doctors')),
            apiFetch(withHospitalQuery('/slots')),
        ]);

        allDoctorsCache = doctors;
        allSlotsCache = slots;

        const doctorSelect = document.getElementById('slot-doctor');
        const populateSelect = (select, placeholder) => {
            const prev = select.value;
            select.innerHTML = `<option value="">${placeholder}</option>`;
            doctors.forEach((doc) => {
                const opt = document.createElement('option');
                opt.value = doc.id;
                const hospSuffix = !selectedHospitalId && doc.hospital_name ? ` — ${doc.hospital_name}` : '';
                opt.textContent = `${doc.name} (${doc.department})${hospSuffix}`;
                select.appendChild(opt);
            });
            select.value = prev;
        };

        populateSelect(doctorSelect, 'Select Doctor');
        populateSelect(filterDoctorEl, 'All Doctors');

        renderSlotsTable();
    } catch (err) {
        console.error('loadSlotsAndDoctors error:', err);
    }
}

function renderSlotsTable() {
    const docId = filterDoctorEl?.value || '';
    const dateVal = filterSlotDateEl?.value || '';
    const statusVal = filterSlotStatusEl?.value || '';

    const filtered = allSlotsCache.filter((s) => {
        if (docId) {
            const matchDoc = allDoctorsCache.find((d) => String(d.id) === String(docId));
            if (matchDoc && s.doctor_name !== matchDoc.name) return false;
        }
        if (dateVal && s.slot_date !== dateVal) return false;
        if (statusVal === 'free' && s.is_booked) return false;
        if (statusVal === 'booked' && !s.is_booked) return false;
        return true;
    });

    const tbody = document.querySelector('#slots-table tbody');
    const emptyEl = document.getElementById('slots-empty');
    const countLabel = document.getElementById('slots-count-label');

    const freeCount = filtered.filter((s) => !s.is_booked).length;
    const bookedCount = filtered.length - freeCount;
    const prefix = filtered.length > 150
        ? `Showing first 150 of ${filtered.length.toLocaleString()} slots`
        : `Showing ${filtered.length.toLocaleString()} slots`;
    countLabel.textContent = `${prefix} (${freeCount.toLocaleString()} free, ${bookedCount.toLocaleString()} booked)`;
    tbody.innerHTML = '';

    if (filtered.length === 0) {
        emptyEl.classList.remove('hidden');
        return;
    }
    emptyEl.classList.add('hidden');

    filtered.slice(0, 150).forEach((slot) => {
        const hospName = slot.hospital_name || 'Apollo Hospital';
        const tr = document.createElement('tr');
        tr.innerHTML = `
            <td><span class="${hospitalTagClass(hospName)}">${escapeHtml(hospName)}</span></td>
            <td><strong>${escapeHtml(slot.doctor_name)}</strong></td>
            <td class="sched-date">${escapeHtml(slot.slot_date)}</td>
            <td class="sched-time" style="font-size:0.86rem;font-weight:600;">${escapeHtml(slot.slot_time)}</td>
            <td>
                <span class="status-badge ${slot.is_booked ? 'status-BOOKED' : 'status-FREE'}">
                    ${slot.is_booked ? 'Booked' : 'Available'}
                </span>
            </td>
        `;
        tbody.appendChild(tr);
    });
}

filterDoctorEl?.addEventListener('change', renderSlotsTable);
filterSlotDateEl?.addEventListener('change', renderSlotsTable);
filterSlotStatusEl?.addEventListener('change', renderSlotsTable);

// Quick time preset buttons
document.querySelectorAll('.chip-btn[data-time]').forEach((chip) => {
    chip.addEventListener('click', () => {
        document.querySelectorAll('.chip-btn[data-time]').forEach((c) => c.classList.remove('active'));
        chip.classList.add('active');
        document.getElementById('slot-time').value = chip.getAttribute('data-time');
    });
});

document.getElementById('add-slot-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const payload = {
        doctor_id: parseInt(document.getElementById('slot-doctor').value, 10),
        slot_date: document.getElementById('slot-date').value,
        slot_time: document.getElementById('slot-time').value,
        is_booked: false,
    };

    try {
        await apiFetch('/slots', { method: 'POST', body: JSON.stringify(payload) });
        showToast(`Added open slot on ${payload.slot_date} at ${payload.slot_time}`, 'success');
        document.getElementById('slot-time').value = '';
        document.querySelectorAll('.chip-btn[data-time]').forEach((c) => c.classList.remove('active'));
        await loadSlotsAndDoctors();
    } catch (err) {
        showToast(`Could not add slot: ${err.message}`, 'error');
    }
});

// ── Doctors & Hospitals Directory ─────────────────────────────────────────
async function loadDirectory() {
    try {
        const [hospitals, doctors] = await Promise.all([
            apiFetch('/hospitals'),
            apiFetch(withHospitalQuery('/doctors')),
        ]);
        allHospitalsCache = hospitals;
        allDoctorsCache = doctors;
        renderHospitalsGrid();
        renderDoctorsGrid();
    } catch (err) {
        console.error('loadDirectory error:', err);
    }
}

function renderHospitalsGrid() {
    const grid = document.getElementById('hospitals-grid');
    if (!grid) return;
    grid.innerHTML = '';
    const list = selectedHospitalId
        ? allHospitalsCache.filter((h) => String(h.id) === String(selectedHospitalId))
        : allHospitalsCache;

    list.forEach((h) => {
        const card = document.createElement('div');
        card.className = 'dir-card';
        card.innerHTML = `
            <div class="dir-card-top">
                <div class="dir-title">${escapeHtml(h.name)}</div>
                <span class="${hospitalTagClass(h.name)}">Tenant #${escapeHtml(h.id)}</span>
            </div>
            <div class="dir-meta">
                <div><strong>City:</strong> ${escapeHtml(h.city || 'Bengaluru')}</div>
                <div><strong>Hours:</strong> ${escapeHtml(h.opening_hours || 'Mon–Sat, 9 AM – 8 PM')}</div>
                ${h.phone ? `<div><strong>Helpline:</strong> ${escapeHtml(h.phone)}</div>` : ''}
            </div>
        `;
        grid.appendChild(card);
    });
}

function renderDoctorsGrid() {
    const grid = document.getElementById('doctors-grid');
    const label = document.getElementById('doctors-count-label');
    if (!grid) return;

    const q = (doctorSearchInput?.value || '').trim().toLowerCase();
    const list = allDoctorsCache.filter((d) => {
        if (!q) return true;
        return `${d.name} ${d.department} ${d.hospital_name || ''}`.toLowerCase().includes(q);
    });

    label.textContent = `Showing ${list.length} specialists`;
    grid.innerHTML = '';

    list.forEach((doc) => {
        const hospName = doc.hospital_name || 'Apollo Hospital';
        const card = document.createElement('div');
        card.className = 'dir-card';
        card.innerHTML = `
            <div class="dir-card-top">
                <div class="patient-cell">
                    <div class="avatar-circle">${escapeHtml(getInitials(doc.name.replace(/^Dr\.?\s*/i, '')))}</div>
                    <div>
                        <div class="dir-title">${escapeHtml(doc.name)}</div>
                        <div class="dir-meta">${escapeHtml(hospName)}</div>
                    </div>
                </div>
                <span class="dept-pill">${escapeHtml(doc.department)}</span>
            </div>
        `;
        grid.appendChild(card);
    });
}

doctorSearchInput?.addEventListener('input', renderDoctorsGrid);

// ── Notifications Tester & Live WhatsApp Preview ──────────────────────────
function buildPreviewMessage() {
    const ev = document.getElementById('notify-event').value;
    const lang = document.getElementById('notify-language').value;
    const patient = document.getElementById('notify-patient').value || 'Patient';
    const hospital = document.getElementById('notify-hospital').value || 'Apollo Hospital';
    const doctor = document.getElementById('notify-doctor').value || 'Dr. Deepti';
    const date = document.getElementById('notify-date').value || '2026-12-23';
    const time = document.getElementById('notify-time').value || '10:00';

    if (ev === 'booked') {
        if (lang === 'Hindi') {
            return `VoxMed AI — अपॉइंटमेंट कन्फर्म हो गया ✅\nअस्पताल: ${hospital}\nमरीज: ${patient}\nडॉक्टर: ${doctor}\nतारीख व समय: ${date} | ${time}\nRef: #VM-999\nकृपया 15 मिनट पहले पहुँचें। धन्यवाद!`;
        }
        if (lang === 'Kannada') {
            return `VoxMed AI — ಅಪಾಯಿಂಟ್‌ಮೆಂಟ್ ದೃಢೀಕರಿಸಲಾಗಿದೆ ✅\nಆಸ್ಪತ್ರೆ: ${hospital}\nರೋಗಿ: ${patient}\nವೈದ್ಯರು: ${doctor}\nದಿನಾಂಕ ಮತ್ತು ಸಮಯ: ${date} | ${time}\nRef: #VM-999\nದಯವಿಟ್ಟು 15 ನಿಮಿಷ ಮುಂಚಿತವಾಗಿ ಬನ್ನಿ. ಧನ್ಯವಾದಗಳು!`;
        }
        if (lang === 'Telugu') {
            return `VoxMed AI — అపాయింట్‌మెంట్ నిర్ధారించబడింది ✅\nఆసుపత్రి: ${hospital}\nరోగి: ${patient}\nవైద్యులు: ${doctor}\nతేదీ & సమయం: ${date} | ${time}\nRef: #VM-999\nదయచేసి 15 నిమిషాలు ముందుగా రండి. ధన్యవాదాలు!`;
        }
        return `VoxMed AI — Appointment Confirmed ✅\nHospital: ${hospital}\nPatient: ${patient}\nDoctor: ${doctor}\nDate & Time: ${date} at ${time}\nRef: #VM-999\nPlease arrive 15 mins early. Thank you!`;
    }

    if (ev === 'canceled') {
        if (lang === 'Hindi') return `VoxMed AI — अपॉइंटमेंट रद्द कर दिया गया ❌\nअस्पताल: ${hospital}\nमरीज: ${patient}\nरद्द की गई तारीख: ${date}\nनया अपॉइंटमेंट बुक करने के लिए कभी भी कॉल करें।`;
        if (lang === 'Kannada') return `VoxMed AI — ಅಪಾಯಿಂಟ್‌ಮೆಂಟ್ ರದ್ದುಗೊಳಿಸಲಾಗಿದೆ ❌\nಆಸ್ಪತ್ರೆ: ${hospital}\nರೋಗಿ: ${patient}\nರದ್ದುಗೊಳಿಸಿದ ದಿನಾಂಕ: ${date}\nಹೊಸ ಅಪಾಯಿಂಟ್‌ಮೆಂಟ್ ಬುಕ್ ಮಾಡಲು ಯಾವಾಗ ಬೇಕಾದರೂ ಕರೆ ಮಾಡಿ.`;
        if (lang === 'Telugu') return `VoxMed AI — అపాయింట్‌మెంట్ రద్దు చేయబడింది ❌\nఆసుపత్రి: ${hospital}\nరోగి: ${patient}\nరద్దు చేయబడిన తేదీ: ${date}\nకొత్త అపాయింట్‌మెంట్ కోసం ఎప్పుడైనా కాల్ చేయండి.`;
        return `VoxMed AI — Appointment Canceled ❌\nHospital: ${hospital}\nPatient: ${patient}\nCanceled Date: ${date}\nCall us anytime to book a new appointment.`;
    }

    if (lang === 'Hindi') return `VoxMed AI — अपॉइंटमेंट रीशेड्यूल हो गया 🔁\nअस्पताल: ${hospital}\nमरीज: ${patient}\nनई तारीख व समय: ${date} | ${time}\nकृपया 15 मिनट पहले पहुँचें। धन्यवाद!`;
    if (lang === 'Kannada') return `VoxMed AI — ಅಪಾಯಿಂಟ್‌ಮೆಂಟ್ ಮರುನಿಗದಿಗೊಳಿಸಲಾಗಿದೆ 🔁\nಆಸ್ಪತ್ರೆ: ${hospital}\nರೋಗಿ: ${patient}\nಹೊಸ ದಿನಾಂಕ ಮತ್ತು ಸಮಯ: ${date} | ${time}\nದಯವಿಟ್ಟು 15 ನಿಮಿಷ ಮುಂಚಿತವಾಗಿ ಬನ್ನಿ. ಧನ್ಯವಾದಗಳು!`;
    if (lang === 'Telugu') return `VoxMed AI — అపాయింట్‌మెంట్ రీషెడ్యూల్ చేయబడింది 🔁\nఆసుపత్రి: ${hospital}\nరోగి: ${patient}\nకొత్త తేదీ & సమయం: ${date} | ${time}\nదయచేసి 15 నిమిషాలు ముందుగా రండి. ధన్యవాదాలు!`;
    return `VoxMed AI — Appointment Rescheduled 🔁\nHospital: ${hospital}\nPatient: ${patient}\nNew Date & Time: ${date} at ${time}\nPlease arrive 15 mins early. Thank you!`;
}

function updateWhatsAppPreview() {
    const el = document.getElementById('wa-preview-text');
    if (el) el.textContent = buildPreviewMessage();
}

['notify-event', 'notify-language', 'notify-patient', 'notify-hospital', 'notify-doctor', 'notify-date', 'notify-time'].forEach((id) => {
    const el = document.getElementById(id);
    if (el) {
        el.addEventListener('input', updateWhatsAppPreview);
        el.addEventListener('change', updateWhatsAppPreview);
    }
});

document.getElementById('notify-test-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const btn = document.getElementById('notify-send-btn');
    const resultBox = document.getElementById('notify-result-box');
    const phone = document.getElementById('notify-phone').value.trim();

    btn.disabled = true;
    btn.querySelector('span').textContent = 'Sending…';
    resultBox.classList.add('hidden');

    const payload = {
        phone,
        event: document.getElementById('notify-event').value,
        language: document.getElementById('notify-language').value,
        channel: document.getElementById('notify-channel').value || null,
        patient_name: document.getElementById('notify-patient').value.trim() || 'Test Patient',
        hospital: document.getElementById('notify-hospital').value.trim() || 'Apollo Hospital',
        doctor: document.getElementById('notify-doctor').value.trim() || 'Dr. Deepti',
        date: document.getElementById('notify-date').value || '2026-12-23',
        time: document.getElementById('notify-time').value || '10:00',
    };

    try {
        const res = await apiFetch('/notifications/test', {
            method: 'POST',
            body: JSON.stringify(payload),
        });
        resultBox.classList.remove('hidden', 'ok', 'fail');
        if (res.sent) {
            const channels = (res.channels || []).map((c) => `${c.channel} (${c.sid})`).join(', ');
            resultBox.classList.add('ok');
            resultBox.textContent = `Delivered to ${res.recipient} via ${channels}`;
            showToast('Confirmation delivered!', 'success');
        } else {
            const errMsg = (res.errors && res.errors.join(' | ')) || res.reason || 'Delivery skipped';
            resultBox.classList.add('fail');
            resultBox.textContent = `Not delivered: ${errMsg}`;
            showToast('Delivery failed — see details', 'error');
        }
    } catch (err) {
        resultBox.classList.remove('hidden', 'ok', 'fail');
        resultBox.classList.add('fail');
        resultBox.textContent = `Error: ${err.message}`;
        showToast(err.message, 'error');
    } finally {
        btn.disabled = false;
        btn.querySelector('span').textContent = 'Send Live Confirmation';
    }
});

// ── Auto Refresh (5s live polling on Appointments view) ──────────────────
setInterval(() => {
    if (authHeader && !dashboardView.classList.contains('hidden')) {
        if (activeSectionId() === 'appointments-section') {
            loadDashboardData();
        }
    }
}, 5000);
