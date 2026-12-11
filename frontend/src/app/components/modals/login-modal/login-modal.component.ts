import { Component } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { AuthService } from '../../../services/auth.service';

@Component({
  selector: 'app-login-modal',
  imports: [FormsModule],
  template: `
@if (auth.loginPromptOpen()) {
  <div class="modal-overlay" (mousedown)="trackMd($event)" (mouseup)="closeIfBg($event)">
    <div class="modal-box" style="max-width:340px;width:92vw">
      <div class="modal-title">登入</div>
      <div style="display:flex;flex-direction:column;gap:10px">
        <div style="font-size:12px;color:var(--text-muted)">未登入僅能檢視，登入後才能新增／編輯／刪除資料。</div>
        <div>
          <div class="modal-label">帳號</div>
          <input class="modal-input" [(ngModel)]="username" (keyup.enter)="submit()" autocomplete="username" />
        </div>
        <div>
          <div class="modal-label">密碼</div>
          <input class="modal-input" type="password" [(ngModel)]="password" (keyup.enter)="submit()" autocomplete="current-password" />
        </div>
        @if (auth.loginError()) {
          <div style="color:var(--red);font-size:12px">{{ auth.loginError() }}</div>
        }
        <div style="display:flex;gap:8px;justify-content:flex-end">
          <button class="empty-btn" (click)="close()">取消</button>
          <button class="empty-btn" [disabled]="submitting" (click)="submit()">{{ submitting ? '登入中…' : '登入' }}</button>
        </div>
      </div>
    </div>
  </div>
}
  `,
})
export class LoginModalComponent {
  username = '';
  password = '';
  submitting = false;
  private mdOnOverlay = false;

  constructor(public auth: AuthService) {}

  close() { this.auth.loginPromptOpen.set(false); }

  trackMd(e: MouseEvent) { this.mdOnOverlay = e.target === e.currentTarget; }
  closeIfBg(e: MouseEvent) {
    if (this.mdOnOverlay && e.target === e.currentTarget) this.close();
    this.mdOnOverlay = false;
  }

  async submit() {
    if (!this.username || !this.password) return;
    this.submitting = true;
    const ok = await this.auth.login(this.username, this.password);
    this.submitting = false;
    if (ok) { this.username = ''; this.password = ''; }
  }
}
