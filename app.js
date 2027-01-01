const state = {
  gpu: "RTX 4090",
  sessions: [],
};

const views = {
  library: document.getElementById("libraryView"),
  sessions: document.getElementById("sessionsView"),
  hardware: document.getElementById("hardwareView"),
};

function showView(viewName) {
  Object.entries(views).forEach(([name, element]) => {
    element.classList.toggle("view-hidden", name !== viewName);
  });

  document.querySelectorAll(".nav-item").forEach((item) => {
    item.classList.toggle("active", item.dataset.view === viewName);
  });

  document.getElementById("mobileMenu").closest(".topbar");
  document.querySelector(".sidebar").classList.remove("open");
}

document.querySelectorAll(".nav-item").forEach((item) => {
  item.addEventListener("click", () => showView(item.dataset.view));
});

document.getElementById("mobileMenu").addEventListener("click", () => {
  document.querySelector(".sidebar").classList.toggle("open");
});

document.getElementById("emptyStart").addEventListener("click", () => showView("library"));

document.querySelectorAll(".gpu-card").forEach((card) => {
  card.addEventListener("click", () => {
    document.querySelectorAll(".gpu-card").forEach((item) => item.classList.remove("selected"));
    card.classList.add("selected");
    state.gpu = card.dataset.gpu;
  });
});

document.querySelectorAll(".filter").forEach((filter) => {
  filter.addEventListener("click", () => {
    document.querySelectorAll(".filter").forEach((item) => item.classList.remove("active"));
    filter.classList.add("active");

    const category = filter.dataset.category;
    document.querySelectorAll(".game-card").forEach((card) => {
      const matches = category === "all" || card.dataset.category.split(" ").includes(category);
      card.style.display = matches ? "" : "none";
    });
  });
});

document.getElementById("gameSearch").addEventListener("input", (event) => {
  const query = event.target.value.trim().toLowerCase();
  document.querySelectorAll(".game-card").forEach((card) => {
    const matches = card.dataset.name.toLowerCase().includes(query);
    card.style.display = matches ? "" : "none";
  });
});

const modal = document.getElementById("launchModal");
const progressBar = document.getElementById("progressBar");
const progressLabel = document.getElementById("progressLabel");
const launchAction = document.getElementById("launchAction");

function openLaunch(gameName) {
  document.getElementById("modalGame").textContent = gameName;
  document.getElementById("modalGpu").textContent = state.gpu;
  progressBar.style.width = "8%";
  progressLabel.textContent = "Перевірка доступності GPU...";
  launchAction.disabled = true;
  launchAction.textContent = "Запуск...";
  modal.classList.add("open");
  modal.setAttribute("aria-hidden", "false");

  window.setTimeout(() => {
    progressBar.style.width = "48%";
    progressLabel.textContent = "Створення віртуальної машини...";
  }, 450);

  window.setTimeout(() => {
    progressBar.style.width = "82%";
    progressLabel.textContent = "Налаштування потокового підключення...";
  }, 950);

  window.setTimeout(() => {
    progressBar.style.width = "100%";
    progressLabel.textContent = "Сервер готовий";
    launchAction.disabled = false;
    launchAction.textContent = "Підключитися";
  }, 1450);

  launchAction.dataset.game = gameName;
}

document.querySelectorAll(".launch-game").forEach((button) => {
  button.addEventListener("click", () => openLaunch(button.dataset.game));
});

document.getElementById("quickStart").addEventListener("click", () => showView("hardware"));

function closeModal() {
  modal.classList.remove("open");
  modal.setAttribute("aria-hidden", "true");
}

document.getElementById("modalClose").addEventListener("click", closeModal);
modal.addEventListener("click", (event) => {
  if (event.target === modal) closeModal();
});

launchAction.addEventListener("click", () => {
  if (launchAction.disabled) return;

  const gameName = launchAction.dataset.game;
  if (!state.sessions.includes(gameName)) {
    state.sessions.push(gameName);
  }
  closeModal();
  renderSessions();
  showView("sessions");
});

function renderSessions() {
  document.getElementById("sessionCount").textContent = state.sessions.length;
  document.getElementById("emptyState").style.display = state.sessions.length ? "none" : "flex";

  const sessionList = document.getElementById("sessionList");
  sessionList.innerHTML = state.sessions.map((gameName, index) => `
    <div class="session-row">
      <div class="session-game-icon">${gameName.charAt(0)}</div>
      <div>
        <h3>${gameName}</h3>
        <p>${state.gpu} · Europe · 24 ms</p>
      </div>
      <span class="session-status">● Активна</span>
      <button class="stop-session" type="button" data-index="${index}">Зупинити</button>
    </div>
  `).join("");

  sessionList.querySelectorAll(".stop-session").forEach((button) => {
    button.addEventListener("click", () => {
      state.sessions.splice(Number(button.dataset.index), 1);
      renderSessions();
    });
  });
}
