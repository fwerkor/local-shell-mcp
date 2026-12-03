import { Navigate, useLocation } from 'react-router-dom';

export default function ChatEntryRedirect() {
  const { search, hash } = useLocation();
  return <Navigate to={{ pathname: '/c/new', search, hash }} replace />;
}
