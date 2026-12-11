import { Injectable, signal } from '@angular/core';
import { HttpClient } from '@angular/common/http';
import { firstValueFrom } from 'rxjs';

@Injectable({ providedIn: 'root' })
export class AuthService {
  authenticated = signal(false);
  username = signal<string | null>(null);
  /** Set true (by the 401 interceptor) whenever a write is attempted while logged out. */
  loginPromptOpen = signal(false);
  loginError = signal('');

  constructor(private http: HttpClient) {}

  async checkSession() {
    const res = await firstValueFrom(
      this.http.get<{ authenticated: boolean; username: string | null }>('/api/auth/me'),
    );
    this.authenticated.set(res.authenticated);
    this.username.set(res.username);
    return res.authenticated;
  }

  async login(username: string, password: string) {
    this.loginError.set('');
    try {
      const res = await firstValueFrom(
        this.http.post<{ username: string }>('/api/auth/login', { username, password }),
      );
      this.authenticated.set(true);
      this.username.set(res.username);
      this.loginPromptOpen.set(false);
      return true;
    } catch (e: any) {
      this.loginError.set(e?.error?.detail ?? '登入失敗');
      return false;
    }
  }

  async logout() {
    await firstValueFrom(this.http.post('/api/auth/logout', {}));
    this.authenticated.set(false);
    this.username.set(null);
  }

  promptLogin() {
    this.loginError.set('');
    this.loginPromptOpen.set(true);
  }
}
