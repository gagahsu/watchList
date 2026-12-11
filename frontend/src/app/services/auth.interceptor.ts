import { HttpInterceptorFn } from '@angular/common/http';
import { inject } from '@angular/core';
import { catchError, throwError } from 'rxjs';
import { AuthService } from './auth.service';

/** A 401 on any write means the visitor isn't logged in: pop the login modal
 * instead of letting the raw error surface (GETs stay public, so this never
 * fires for page views). */
export const authInterceptor: HttpInterceptorFn = (req, next) => {
  const auth = inject(AuthService);
  return next(req).pipe(
    catchError((err) => {
      if (err.status === 401 && req.method !== 'GET') {
        auth.authenticated.set(false);
        auth.promptLogin();
      }
      return throwError(() => err);
    }),
  );
};
